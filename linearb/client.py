import logging
import math
import random
import re
import threading
import time
from email.utils import parsedate_to_datetime
from datetime import datetime, timezone

import requests

logger = logging.getLogger(__name__)


class JobPendingError(RuntimeError):
    """
    We stopped waiting for an async job, but LinearB may still finish it later.
    Not a rejection: the items can appear after this is raised, so re-submitting
    straight away could create them twice.
    """

    def __init__(self, description: str, job_id: str, reason: str):
        self.job_id = job_id
        super().__init__(
            f"{description}: {reason} (job_id: {job_id}). The job may still be running in LinearB "
            f"and finish later. Check in LinearB whether its items "
            f"show up before trying again, so nothing is created twice"
        )


class AmbiguousWriteError(RuntimeError):
    """
    A non-idempotent write (POST/PATCH) may or may not have been applied:
    the request was sent but the response was a 502/504, a read timeout or a
    dropped connection. The client does NOT re-send it automatically —
    the caller should re-read state (verify-after-write) before retrying.
    """

    def __init__(self, method: str, path: str, cause: str):
        self.method, self.path, self.cause = method, path, cause
        super().__init__(
            f"{method} {path} may or may not have been applied ({cause}). "
            "Not retried automatically — verify state before re-running."
        )


_ERROR_MSG_MAX = 200
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


def _error_summary(resp) -> str:
    """
    Safe one-line description of an error response body for logging.

    The raw body is never logged: it can echo request items or other users'
    records. Only the API's own message is kept — `detail`/`message` when it
    is a string, or for a 422 `detail` list each item's `loc` and `msg`
    (never `input`). Non-JSON bodies contribute nothing. Any email address
    left in the message is replaced with <email>.
    """
    try:
        body = resp.json()
    except Exception:
        return ""
    if not isinstance(body, dict):
        return ""
    detail = body.get("detail")
    if detail is None:                     # absent or null → fall back to "message"
        detail = body.get("message")
    if isinstance(detail, str):
        msg = detail
    elif isinstance(detail, list):
        parts = []
        for item in detail:
            if not isinstance(item, dict):
                continue
            loc = ".".join(str(p) for p in item.get("loc", []) if not isinstance(p, (dict, list)))
            text = item.get("msg")
            if isinstance(text, str):
                parts.append(f"{loc}: {text}" if loc else text)
        msg = "; ".join(parts)
    else:
        return ""
    return _EMAIL_RE.sub("<email>", msg)[:_ERROR_MSG_MAX]


class RateLimiter:
    """
    Token bucket per endpoint template.
    /api/v2/teams/123/members and /api/v2/teams/456/members share one bucket.
    """

    _ID_SEGMENT = re.compile(r"/(\d+|[^/]+@[^/]+|[0-9a-f]{8}-[0-9a-f-]{27,})(?=/|$)", re.I)

    def __init__(self, per_minute: float):
        self.per_minute = per_minute
        self.capacity = max(1.0, float(per_minute))
        self.refill_per_sec = per_minute / 60.0
        self._buckets: dict[str, list] = {}       # template -> [tokens, last_ts]
        self._lock = threading.Lock()

    @classmethod
    def template(cls, path: str) -> str:
        return cls._ID_SEGMENT.sub("/{id}", path.split("?", 1)[0])

    def acquire(self, path: str) -> float:
        """Block until a token is available. Returns seconds waited."""
        if not self.per_minute:
            return 0.0
        key = self.template(path)
        waited = 0.0
        logged = False
        while True:
            with self._lock:
                now = time.monotonic()
                tokens, last = self._buckets.get(key, [self.capacity, now])
                tokens = min(self.capacity, tokens + (now - last) * self.refill_per_sec)
                if tokens >= 1:
                    self._buckets[key] = [tokens - 1, now]
                    return waited
                wait = (1 - tokens) / self.refill_per_sec
                self._buckets[key] = [tokens, now]
            if not logged:                     # log once per acquire, not per sleep
                logger.debug(f"  ⏱ Pacing {key}: waiting {wait:.1f}s (limit {self.per_minute}/min)")
                logged = True
            time.sleep(wait)
            waited += wait


class LinearBClient:
    """
    Base HTTP client for the LinearB public API.
    Handles auth, retries, rate limiting, error logging and pagination.

    All API modules (teams, users, services, …) take an instance of this
    class so auth and session config never repeat.
    """

    BASE_URL = "https://public-api.linearb.io"

    # ── H1: retry policy ──────────────────────────────────────────────────────
    MAX_RETRIES = 5                              # max 429 retries
    RETRY_BACKOFF = [60, 60, 120, 120, 180]      # 429 without Retry-After (per-minute window)
    MAX_TRANSIENT_RETRIES = 5                    # 502/503/504 + network errors
    BACKOFF_BASE = 2                             # seconds
    BACKOFF_CAP = 120                            # seconds
    MAX_RETRY_AFTER = 300                        # never sleep longer than this on a header
    TRANSIENT_STATUSES = {502, 503, 504}
    SAFE_METHODS = {"GET", "PUT", "DELETE", "HEAD", "OPTIONS"}

    # ── H2: rate limit ────────────────────────────────────────────────────────
    DEFAULT_RATE_LIMIT_PER_MIN = 55              # docs: 60/min per endpoint

    # ── H3: page-size caps per endpoint (live schema 2026-10-20) ──────────────
    PAGE_SIZE_LIMITS = {
        "/api/v1/users": 1000,
        # The API accepts 50, but LinearB serves that size from a cache that can be
        # many minutes old, hiding teams just created. 49 is answered live.
        "/api/v2/teams": 49,
    }
    DEFAULT_MAX_PAGE_SIZE = 100

    def __init__(self, api_key: str, rate_limit_per_min: float = None):
        self.session = requests.Session()
        self.session.headers.update({
            "x-api-key":     api_key,
            "Content-Type":  "application/json",
        })
        if rate_limit_per_min is None:
            rate_limit_per_min = self.DEFAULT_RATE_LIMIT_PER_MIN
        self.rate_limiter = RateLimiter(rate_limit_per_min)

    # ── Retry helpers ─────────────────────────────────────────────────────────

    @classmethod
    def _parse_retry_after(cls, value):
        """Retry-After as seconds (int) — accepts delta-seconds or an HTTP date."""
        if value is None or value == "":
            return None
        try:
            return max(0, min(cls.MAX_RETRY_AFTER, int(float(value))))
        except (TypeError, ValueError):
            pass
        try:
            when = parsedate_to_datetime(str(value))
            if when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)
            delta = (when - datetime.now(timezone.utc)).total_seconds()
            return max(0, min(cls.MAX_RETRY_AFTER, math.ceil(delta)))
        except (TypeError, ValueError, IndexError, OverflowError):
            return None

    @classmethod
    def _transient_backoff(cls, attempt: int) -> float:
        """Exponential backoff with jitter: 2s, 4s, 8s … capped at 120s."""
        ceiling = min(cls.BACKOFF_CAP, cls.BACKOFF_BASE * (2 ** attempt))
        return round(random.uniform(ceiling / 2, ceiling), 2)

    # ── Low-level HTTP ────────────────────────────────────────────────────────

    def _request(self, method: str, path: str, idempotent: bool = None, **kwargs) -> requests.Response:
        url = f"{self.BASE_URL}{path}"
        # (connect_timeout, read_timeout) — POST/PUT of large payloads needs longer read timeout
        default_timeout = (10, 60) if method in ("POST", "PUT", "PATCH") else (10, 30)
        kwargs.setdefault("timeout", default_timeout)
        safe_to_resend = method in self.SAFE_METHODS if idempotent is None else idempotent

        rate_limited = 0
        transient = 0
        while True:
            self.rate_limiter.acquire(path)
            try:
                resp = self.session.request(method, url, **kwargs)
            except requests.exceptions.ConnectTimeout as e:
                # Never reached the server — always safe to re-send
                cause = f"connect timeout: {e.__class__.__name__}"
                sent = False
                error = e
            except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
                cause = f"{e.__class__.__name__}"
                sent = True
                error = e
            else:
                cause = None

            if cause is not None:
                if sent and not safe_to_resend:
                    logger.error(f"  ✗ {method} {path} → {cause} after the request was sent")
                    raise AmbiguousWriteError(method, path, cause)
                if transient >= self.MAX_TRANSIENT_RETRIES:
                    logger.error(f"  ✗ {method} {path} → {cause}; giving up after {transient} retries")
                    raise error
                wait = self._transient_backoff(transient)
                transient += 1
                logger.warning(f"  ↻ {method} {path} → {cause} — retrying in {wait}s "
                               f"[attempt {transient}/{self.MAX_TRANSIENT_RETRIES}]")
                time.sleep(wait)
                continue

            status = resp.status_code

            if status == 429:
                if rate_limited >= self.MAX_RETRIES:
                    raise RuntimeError(
                        f"Rate limit not cleared after {self.MAX_RETRIES} retries for {method} {path}"
                    )
                retry_after = self._parse_retry_after(getattr(resp, "headers", {}).get("Retry-After"))
                wait = retry_after if retry_after is not None else \
                    self.RETRY_BACKOFF[min(rate_limited, len(self.RETRY_BACKOFF) - 1)]
                rate_limited += 1
                logger.warning(f"  ⏳ Rate limited (429) — waiting {wait}s "
                               f"[attempt {rate_limited}/{self.MAX_RETRIES}]")
                time.sleep(wait)
                continue

            if status in self.TRANSIENT_STATUSES:
                # 503 = not processed → safe for every method. 502/504 = unknown outcome.
                if status != 503 and not safe_to_resend:
                    logger.error(f"  ✗ {method} {path} → HTTP {status}: {_error_summary(resp)}")
                    raise AmbiguousWriteError(method, path, f"HTTP {status}")
                if transient < self.MAX_TRANSIENT_RETRIES:
                    retry_after = self._parse_retry_after(getattr(resp, "headers", {}).get("Retry-After"))
                    wait = retry_after if retry_after is not None else self._transient_backoff(transient)
                    transient += 1
                    logger.warning(f"  ↻ {method} {path} → HTTP {status} — retrying in {wait}s "
                                   f"[attempt {transient}/{self.MAX_TRANSIENT_RETRIES}]")
                    time.sleep(wait)
                    continue
                logger.error(f"  ✗ {method} {path} → HTTP {status}; giving up after {transient} retries")
                resp.raise_for_status()

            if not resp.ok:
                logger.error(f"  ✗ {method} {path} → HTTP {status}: {_error_summary(resp)}")
            resp.raise_for_status()
            return resp

    def get(self, path: str, params: dict = None) -> dict:
        return self._request("GET", path, params=params).json()

    def post(self, path: str, json=None, idempotent: bool = False) -> dict:
        return self._request("POST", path, idempotent=idempotent, json=json).json()

    def patch(self, path: str, json: dict = None, idempotent: bool = False, params: dict = None) -> dict:
        kwargs = {"json": json}
        if params:
            kwargs["params"] = params
        return self._request("PATCH", path, idempotent=idempotent, **kwargs).json()

    def put(self, path: str, json: dict = None) -> dict:
        return self._request("PUT", path, json=json).json()

    def delete(self, path: str) -> bool:
        resp = self._request("DELETE", path)
        return resp.status_code in (200, 204)

    # ── Job polling ───────────────────────────────────────────────────────────

    JOB_POLL_ERROR_TOLERANCE = 3

    def wait_for_job(
        self,
        job_id: str,
        description: str = "Job",
        poll_interval: int = 10,
        timeout_seconds: int = None,
        items: int = None,
    ) -> dict:
        """
        Poll GET /api/v1/jobs/status/{job_id} until the job completes or fails.
        Raises RuntimeError if the job ends in a failed state, and JobPendingError
        (a RuntimeError) if we stop waiting while it may still be running.

        A `completed` job can still have rejected items, e.g.
          {"status": "completed", "summary": {"total": 1, "successful": 0, "failed": 1},
           "errors": [{"name": "...", "error": "Name contains invalid ..."}]}
        Those are logged as warnings (one line per item) rather than raised, so a
        bulk sync with one bad row still processes the rest. Returns the final
        status dict so callers can count `summary.successful` / read `errors`.

        LinearB creates/update operations (teams, users) are async — they return
        a job_id immediately. Always call this before assuming the entity exists.

        Args:
            poll_interval:   Seconds between polls (default 10s).
            timeout_seconds: Max total wait. Default scales with batch size:
                             max(15 min, 1 min per 1,000 items).
            items:           Number of entities in the batch (sizes the timeout).
        """
        if timeout_seconds is None:
            timeout_seconds = max(900, 60 * math.ceil((items or 0) / 1000))
        path = f"/api/v1/jobs/status/{job_id}"
        logger.info(f"  ⏳ Waiting for: {description} (job_id: {job_id}, timeout: {timeout_seconds}s)")
        start = time.monotonic()
        deadline = start + timeout_seconds
        status = ""
        message = ""
        consecutive_errors = 0
        while True:
            try:
                data = self.get(path)
                consecutive_errors = 0
            except (requests.RequestException, RuntimeError) as e:
                consecutive_errors += 1
                if consecutive_errors > self.JOB_POLL_ERROR_TOLERANCE:
                    raise JobPendingError(
                        description, job_id,
                        f"status polling failed {consecutive_errors} times in a row, last error: {e}",
                    ) from e
                logger.warning(f"  ↻ Status poll error ({consecutive_errors}/"
                               f"{self.JOB_POLL_ERROR_TOLERANCE}) — will retry: {e}")
                data = None
            if data is not None:
                status = data.get("status", "")
                message = data.get("message", "")
                elapsed = int(time.monotonic() - start)
                logger.info(f"  ↻ {status} ({elapsed}s elapsed)" + (f" — {message}" if message else ""))
                if status in ("completed", "failed"):
                    break
            if time.monotonic() >= deadline:
                raise JobPendingError(
                    description, job_id,
                    f"timed out after {timeout_seconds}s, last status: {status or 'unknown'}",
                )
            time.sleep(poll_interval)
        if status != "completed":
            raise RuntimeError(f"{description} failed: {message}")
        summary = data.get("summary") or {}
        errors = data.get("errors") or []
        failed = summary.get("failed") or len(errors)
        if failed:
            total = summary.get("total", "?")
            logger.warning(f"  ⚠ {description} completed with {failed} of {total} item(s) rejected:")
            for err in errors:
                if isinstance(err, dict):
                    who = err.get("name") or err.get("email") or "?"
                    logger.warning(f"    ✗ {who}: {err.get('error') or err}")
                else:
                    logger.warning(f"    ✗ {err}")
        else:
            logger.info(f"  ✓ {description} completed")
        return data

    # ── Pagination helper ─────────────────────────────────────────────────────

    def max_page_size(self, path: str) -> int:
        return self.PAGE_SIZE_LIMITS.get(RateLimiter.template(path), self.DEFAULT_MAX_PAGE_SIZE)

    def paginate(self, path: str, params: dict = None, page_size: int = None):
        """
        Yield every item from a paginated GET endpoint.

        - page_size defaults to, and is clamped at, the endpoint's maximum
          (users 1,000; teams 49; others 100).
        - Stops on an empty page or when the server-reported total is reached —
          never on "fewer items than requested", which silently truncated
          results whenever the server capped page size below the request.
        - Offset advances by the number of items actually returned.
        """
        limit = self.max_page_size(path)
        size = limit if not page_size else min(int(page_size), limit)
        if page_size and int(page_size) > limit:
            logger.debug(f"  page_size {page_size} clamped to {limit} for {path}")
        params = dict(params or {})
        params["page_size"] = size
        offset = 0
        fetched = 0
        previous_page = None
        while True:
            params["offset"] = offset
            data = self.get(path, params=params)
            items = data.get("items", []) or []
            if not items:
                break
            # Compare the whole page: different pages can share a first item.
            page = repr(items)
            if page == previous_page:
                logger.warning(f"  ⚠ {path} returned the same page for offset {offset} — "
                               "stopping to avoid an infinite loop")
                break
            previous_page = page
            yield from items
            fetched += len(items)
            total = data.get("total")
            if isinstance(total, int) and not isinstance(total, bool) and fetched >= total:
                break
            offset += len(items)
        logger.debug(f"  Fetched {fetched} item(s) from {path}")
