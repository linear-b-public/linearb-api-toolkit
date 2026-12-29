"""
Hardening (H1 retry, H2 rate limit, H3 pagination/jobs/measurements).
"""
from unittest.mock import MagicMock, patch

import pytest
import requests

from linearb.client import AmbiguousWriteError, LinearBClient, RateLimiter
from linearb.measurements import MeasurementsAPI


def resp(status=200, json_data=None, headers=None):
    r = MagicMock()
    r.status_code = status
    r.ok = 200 <= status < 400
    r.headers = headers or {}
    r.json.return_value = json_data if json_data is not None else {}
    r.text = str(json_data)
    if r.ok:
        r.raise_for_status.return_value = None
    else:
        r.raise_for_status.side_effect = requests.HTTPError(f"HTTP {status}", response=r)
    return r


@pytest.fixture
def client():
    return LinearBClient("test-key-123456789", rate_limit_per_min=0)   # limiter off


def run_seq(client, method, seq, **kw):
    it = iter(seq)

    def fake(*a, **k):
        nxt = next(it)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt

    calls = MagicMock(side_effect=fake)
    with patch.object(client.session, "request", calls), patch("time.sleep") as sleep:
        out = getattr(client, method)("/api/v2/teams", **kw)
    return out, calls.call_count, sleep


# ── H1: retries ────────────────────────────────────────────────────────────────

class TestRetry:

    @pytest.mark.parametrize("status", [502, 503, 504])
    def test_get_retries_transient_5xx(self, client, status):
        out, n, _ = run_seq(client, "get", [resp(status), resp(200, {"ok": 1})])
        assert out == {"ok": 1} and n == 2

    @pytest.mark.parametrize("exc", [requests.exceptions.ConnectionError("reset"),
                                     requests.exceptions.ReadTimeout("slow"),
                                     requests.exceptions.ConnectTimeout("no route")])
    def test_get_retries_network_errors(self, client, exc):
        out, n, _ = run_seq(client, "get", [exc, resp(200, {"ok": 1})])
        assert out == {"ok": 1} and n == 2

    def test_gives_up_after_max_transient_retries(self, client):
        seq = [resp(503)] * (LinearBClient.MAX_TRANSIENT_RETRIES + 1)
        with pytest.raises(requests.HTTPError):
            run_seq(client, "get", seq)

    def test_backoff_is_exponential_with_jitter_and_capped(self):
        for attempt in range(10):
            wait = LinearBClient._transient_backoff(attempt)
            ceiling = min(LinearBClient.BACKOFF_CAP, 2 * 2 ** attempt)
            assert ceiling / 2 <= wait <= ceiling

    def test_post_retried_on_503_and_429(self, client):
        out, n, _ = run_seq(client, "post", [resp(503), resp(429, headers={"Retry-After": "1"}),
                                             resp(200, {"job_id": "j"})], json={})
        assert out == {"job_id": "j"} and n == 3

    def test_post_retried_after_connect_timeout(self, client):
        out, n, _ = run_seq(client, "post", [requests.exceptions.ConnectTimeout("x"),
                                             resp(200, {"job_id": "j"})], json={})
        assert n == 2

    @pytest.mark.parametrize("first", [resp(502), resp(504), requests.exceptions.ReadTimeout("x"),
                                       requests.exceptions.ConnectionError("reset")])
    def test_post_not_resent_when_outcome_unknown(self, client, first):
        with pytest.raises(AmbiguousWriteError):
            run_seq(client, "post", [first, resp(200)], json={})

    def test_idempotent_post_is_resent(self, client):
        out, n, _ = run_seq(client, "post", [resp(502), resp(200, {"ok": 1})],
                            json={}, idempotent=True)
        assert n == 2

    def test_put_and_delete_always_safe(self, client):
        _, n, _ = run_seq(client, "put", [resp(504), resp(200, {})], json={})
        assert n == 2
        with patch.object(client.session, "request", side_effect=[resp(502), resp(204)]), \
             patch("time.sleep"):
            assert client.delete("/api/v2/teams/1") is True

    def test_ambiguous_error_is_runtime_error(self):
        assert issubclass(AmbiguousWriteError, RuntimeError)


class TestRetryAfter:

    def test_seconds(self):
        assert LinearBClient._parse_retry_after("45") == 45

    def test_http_date_does_not_crash(self):
        # F2: an HTTP-date header used to raise ValueError
        val = LinearBClient._parse_retry_after("Wed, 21 Oct 2015 07:28:00 GMT")
        assert val == 0                       # in the past → no wait

    def test_garbage_falls_back(self):
        assert LinearBClient._parse_retry_after("soon") is None

    def test_capped(self):
        assert LinearBClient._parse_retry_after("99999") == LinearBClient.MAX_RETRY_AFTER

    def test_http_date_used_for_429(self, client):
        _, n, sleep = run_seq(client, "get", [resp(429, headers={"Retry-After": "Wed, 21 Oct 2015 07:28:00 GMT"}),
                                              resp(200, {})])
        sleep.assert_called_once_with(0)


# ── H2: rate limiting ─────────────────────────────────────────────────────────

class TestRateLimiter:

    def test_template_groups_ids(self):
        assert RateLimiter.template("/api/v2/teams/123/members") == "/api/v2/teams/{id}/members"
        assert RateLimiter.template("/api/v2/teams/9/members/a@b.com") == \
            "/api/v2/teams/{id}/members/{id}"
        assert RateLimiter.template("/api/v1/users?x=1") == "/api/v1/users"

    def test_burst_then_paces(self):
        clock = [1000.0]
        sleeps = []

        def fake_sleep(s):
            sleeps.append(s)
            clock[0] += s

        lim = RateLimiter(60)                       # 1 token per second
        with patch("time.monotonic", side_effect=lambda: clock[0]), \
             patch("time.sleep", side_effect=fake_sleep):
            for _ in range(60):
                assert lim.acquire("/api/v1/users") == 0.0
            waited = lim.acquire("/api/v1/users")
        assert waited == pytest.approx(1.0, abs=0.01)
        assert len(sleeps) == 1

    def test_pacing_logged_once_per_acquire(self, caplog):
        """The pacing line is logged once per acquire() even when it sleeps more
        than once (SonarCloud: no float equality on `waited`)."""
        clock = [0.0]

        def short_sleep(s):
            clock[0] += s / 2                       # each sleep refills only half the gap

        lim = RateLimiter(60)
        caplog.set_level("DEBUG", logger="linearb.client")
        with patch("time.monotonic", side_effect=lambda: clock[0]), \
             patch("time.sleep", side_effect=short_sleep) as sl:
            for _ in range(60):
                lim.acquire("/api/v1/users")
            lim.acquire("/api/v1/users")
        assert sl.call_count > 1
        assert caplog.text.count("Pacing") == 1

    def test_buckets_are_per_endpoint(self):
        clock = [0.0]
        lim = RateLimiter(1)
        with patch("time.monotonic", side_effect=lambda: clock[0]), patch("time.sleep") as sl:
            lim.acquire("/api/v1/users")
            lim.acquire("/api/v2/teams")            # separate bucket → no wait
        sl.assert_not_called()

    def test_disabled_when_zero(self):
        with patch("time.sleep") as sl:
            for _ in range(500):
                RateLimiter(0).acquire("/api/v1/users")
        sl.assert_not_called()

    def test_client_default_is_55_per_min(self):
        assert LinearBClient("k" * 12).rate_limiter.per_minute == 55

    def test_client_calls_limiter_per_request(self, client):
        client.rate_limiter = MagicMock()
        with patch.object(client.session, "request", return_value=resp(200, {})):
            client.get("/api/v2/teams/5")
        client.rate_limiter.acquire.assert_called_once_with("/api/v2/teams/5")


# ── H3: pagination ────────────────────────────────────────────────────────────

class TestPagination:

    def _server(self, total, cap):
        """Fake server holding `total` items that silently caps page size at `cap`."""
        data = [{"id": i} for i in range(total)]
        seen = []

        def get(path, params=None):
            seen.append(dict(params))
            size = min(params["page_size"], cap)
            off = params["offset"]
            return {"items": data[off:off + size], "total": total}
        return get, seen

    def test_server_cap_below_request_returns_everything(self, client):
        """F4 regression: server returns 10 per page while we asked for 50."""
        get, _ = self._server(total=95, cap=10)
        with patch.object(client, "get", side_effect=get):
            items = list(client.paginate("/api/v2/teams", page_size=50))
        assert len(items) == 95 and items[-1]["id"] == 94

    def test_users_page_at_1000(self, client):
        get, seen = self._server(total=25_000, cap=1000)
        with patch.object(client, "get", side_effect=get):
            items = list(client.paginate("/api/v1/users"))
        assert len(items) == 25_000
        assert len(seen) == 25                      # O(pages): 25 calls, not 500
        assert all(p["page_size"] == 1000 for p in seen)

    def test_teams_never_request_the_cached_page_size(self, client):
        """page_size=50 is served from a stale cache that hides new teams (seen live)."""
        get, seen = self._server(total=120, cap=50)
        with patch.object(client, "get", side_effect=get):
            items = list(client.paginate("/api/v2/teams", page_size=500))
        assert len(items) == 120
        assert max(p["page_size"] for p in seen) == 49

    def test_unknown_endpoint_defaults_to_100(self, client):
        assert client.max_page_size("/api/v1/whatever") == 100

    def test_stops_at_total_without_extra_call(self, client):
        get, seen = self._server(total=100, cap=50)
        with patch.object(client, "get", side_effect=get):
            list(client.paginate("/api/v2/teams"))
        assert len(seen) == 3

    def test_users_api_and_teams_api_use_endpoint_max(self, client):
        from linearb.teams import TeamsAPI
        from linearb.users import UsersAPI
        get, seen = self._server(total=3, cap=1000)
        with patch.object(client, "get", side_effect=get):
            list(UsersAPI(client).list())
            list(TeamsAPI(client).list())
        assert seen[0]["page_size"] == 1000
        assert seen[1]["page_size"] == 49


# ── H3: job polling ───────────────────────────────────────────────────────────

class TestWaitForJob:

    def test_tolerates_transient_poll_errors(self, client):
        seq = iter([requests.HTTPError("502"), RuntimeError("Rate limit"),
                    {"status": "pending"}, {"status": "completed"}])

        def get(path, params=None):
            nxt = next(seq)
            if isinstance(nxt, Exception):
                raise nxt
            return nxt

        with patch.object(client, "get", side_effect=get), patch("time.sleep"):
            client.wait_for_job("j1")

    def test_too_many_consecutive_poll_errors_raise(self, client):
        with patch.object(client, "get", side_effect=requests.HTTPError("502")), \
             patch("time.sleep"), pytest.raises(RuntimeError, match="may still be running"):
            client.wait_for_job("j1")

    def test_timeout_scales_with_batch_size(self, client, caplog):
        caplog.set_level("INFO")
        with patch.object(client, "get", return_value={"status": "completed"}), patch("time.sleep"):
            client.wait_for_job("j1", items=25_000)
            client.wait_for_job("j2", items=10)
        text = caplog.text
        assert "timeout: 1500s" in text and "timeout: 900s" in text


# ── H3: measurements ──────────────────────────────────────────────────────────

class TestMeasurements:

    def test_default_limit_is_100(self, client):
        api = MeasurementsAPI(client)
        with patch.object(client, "post", return_value=[]) as post:
            api.query([{"name": "releases.count"}])
        assert post.call_args.kwargs["json"]["limit"] == 100
        assert post.call_args.kwargs["idempotent"] is True

    def test_query_all_walks_offset_and_merges(self, client):
        api = MeasurementsAPI(client)
        groups = [{"team_id": i, "v": i} for i in range(230)]

        def post(path, json=None, idempotent=False):
            off, lim = json.get("offset", 0), json["limit"]
            return [{"after": "2026-01-01", "before": "2026-01-31",
                     "metrics": groups[off:off + lim]}]

        with patch.object(client, "post", side_effect=post) as p:
            out = api.query_all([{"name": "releases.count"}], group_by="team")
        assert len(out) == 1 and len(out[0]["metrics"]) == 230
        assert p.call_count == 4        # 100 + 100 + 30, then the empty page that ends it

    def test_query_all_short_pages_do_not_end_it(self, client):
        """A server capping rows below `limit` (60 < 100)
        must not truncate results — only a page with zero rows ends the walk."""
        api = MeasurementsAPI(client)
        groups = [{"team_id": i} for i in range(150)]

        def post(path, json=None, idempotent=False):
            off = json.get("offset", 0)
            return [{"after": "a", "before": "b", "metrics": groups[off:off + 60]}]

        with patch.object(client, "post", side_effect=post):
            out = api.query_all([{"name": "m"}], limit=100)
        assert out[0]["metrics"] == groups

    def test_query_all_accepts_total_envelope(self, client):
        api = MeasurementsAPI(client)
        page = {"total": 1, "items": [{"after": "a", "before": "b", "metrics": [{"x": 1}]}]}
        with patch.object(client, "post", return_value=page):
            out = api.query_all([{"name": "m"}])
        assert out[0]["metrics"] == [{"x": 1}]

    def test_query_all_warns_on_null_values(self, client, caplog):
        api = MeasurementsAPI(client)
        with patch.object(client, "post",
                          return_value=[{"after": "a", "before": "b", "metrics": [{"x": None}]}]):
            api.query_all([{"name": "m"}])
        assert "null values" in caplog.text


# ── Retry exhaustion ────────────────────────────

class TestRetryExhaustion:

    @pytest.mark.parametrize("exc", [requests.exceptions.ConnectionError("reset"),
                                     requests.exceptions.ReadTimeout("slow")])
    def test_exhausted_network_error_reraises_original(self, client, caplog, exc):
        seq = [exc] * (LinearBClient.MAX_TRANSIENT_RETRIES + 1)
        with pytest.raises(type(exc)) as raised:
            run_seq(client, "get", seq)
        assert raised.value is exc
        assert "giving up after 5 retries" in caplog.text

    @pytest.mark.parametrize("status", [502, 503, 504])
    def test_exhausted_transient_status_logs_retry_count(self, client, caplog, status):
        seq = [resp(status)] * (LinearBClient.MAX_TRANSIENT_RETRIES + 1)
        with pytest.raises(requests.HTTPError):
            run_seq(client, "get", seq)
        assert f"HTTP {status}; giving up after 5 retries" in caplog.text


# ── Error logging never echoes response bodies (H9 / PII) ─────────────────────

OTHER = "someone.else@corp.com"


def _non_json_resp(status, text):
    r = resp(status)
    r.json.side_effect = ValueError("not json")
    r.text = text
    return r


class TestErrorLogging:

    @pytest.mark.parametrize("bad, expected", [
        # plain 4xx: message kept, echoed record dropped
        (resp(409, {"detail": "User already exists",
                    "existing": {"id": 7, "email": OTHER, "name": "Someone Else"}}),
         "HTTP 409: User already exists"),
        # 'message' key instead of 'detail'
        (resp(400, {"message": "Bad request", "data": [{"email": OTHER}]}),
         "HTTP 400: Bad request"),
        # 422 detail list: loc + msg per item, never input
        (resp(422, {"detail": [
            {"loc": ["body", 0, "email"], "msg": "value is not a valid email", "input": OTHER},
            {"loc": ["body", 1, "name"], "msg": "field required", "input": {"email": OTHER}},
        ]}),
         "HTTP 422: body.0.email: value is not a valid email; body.1.name: field required"),
        # non-JSON body: nothing from the body
        (_non_json_resp(400, f"<html>error for {OTHER}</html>"), "HTTP 400: "),
    ])
    def test_error_line_logs_status_and_message_only(self, client, caplog, bad, expected):
        caplog.set_level("DEBUG")
        with pytest.raises(requests.HTTPError):
            run_seq(client, "get", [bad])
        assert expected in caplog.text
        assert OTHER not in caplog.text
        assert "Someone Else" not in caplog.text

    @pytest.mark.parametrize("status", [502, 504])
    def test_uncertain_write_line_logs_no_body(self, client, caplog, status):
        """502/504 on a POST: outcome unknown → AmbiguousWriteError; the log line and
        the exception carry status + API message, never the echoed body."""
        caplog.set_level("DEBUG")
        bad = resp(status, {"detail": "Bad gateway", "request": {"users": [{"email": OTHER}]}})
        with pytest.raises(AmbiguousWriteError) as exc:
            run_seq(client, "post", [bad, resp(200)], json=[{"email": "csv@x.com"}])
        assert f"HTTP {status}: Bad gateway" in caplog.text
        assert "may or may not have been applied" in str(exc.value)
        assert OTHER not in caplog.text and OTHER not in str(exc.value)

    def test_null_detail_falls_back_to_message(self, client, caplog):
        caplog.set_level("DEBUG")
        with pytest.raises(requests.HTTPError):
            run_seq(client, "get", [resp(404, {"detail": None, "message": "User not found"})])
        assert "HTTP 404: User not found" in caplog.text

    def test_email_in_api_message_is_redacted(self, client, caplog):
        caplog.set_level("DEBUG")
        with pytest.raises(requests.HTTPError):
            run_seq(client, "get", [resp(409, {"detail": "User bob@x.com already exists"})])
        assert "HTTP 409: User <email> already exists" in caplog.text
        assert "bob@x.com" not in caplog.text

    def test_error_message_is_truncated(self, client, caplog):
        caplog.set_level("DEBUG")
        with pytest.raises(requests.HTTPError):
            run_seq(client, "get", [resp(400, {"detail": "x" * 1000})])
        line = next(r.getMessage() for r in caplog.records if "HTTP 400" in r.getMessage())
        assert line.count("x") == 200
