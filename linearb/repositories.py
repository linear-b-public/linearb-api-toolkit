"""
LinearB Git Repositories API
https://public-api.linearb.io/docs  (tag: Git Repositories)

Endpoints
─────────
  GET    /api/v1/git/repositories    list repos + monitoring state
                                     (page / page_size ≤ 100; filters: name, provider_id,
                                     integration_ids, state, visibility — comma lists allowed)
  PATCH  /api/v1/git/repositories    set repos to monitored / not_monitored, ≤ 100 per call.
                                     Same as Settings > Git > Repositories. Each repo is
                                     applied or rejected on its own ({applied, rejected[code,
                                     message]}); a repo already in the requested state counts
                                     as applied, so the call is safe to re-send.

Only repos LinearB has already discovered (visible to the git integration) can be
monitored — the API takes LinearB repo ids, not URLs.
"""

from __future__ import annotations

from .client import LinearBClient

SETTABLE_STATES = ("monitored", "not_monitored")
MAX_PATCH_BATCH = 100
MAX_PAGE_SIZE = 100


def normalize_url(url: str | None) -> str:
    """Lower-case, strip whitespace, trailing '/' and '.git' so CSV and API URLs compare equal."""
    u = (url or "").strip().lower().rstrip("/")
    return u[:-4] if u.endswith(".git") else u


class RepositoriesAPI:
    PATH = "/api/v1/git/repositories"

    def __init__(self, client: LinearBClient):
        self.client = client

    def list(self, state: str = None, integration_ids=None, name: str = None,
             visibility: str = None) -> list[dict]:
        """
        Return every repo matching the filters. This endpoint pages with `page`
        (1-based), not `offset`, so it doesn't use LinearBClient.paginate().
        Stops on an empty page or once `total` items are fetched.
        """
        params = {"page_size": MAX_PAGE_SIZE}
        if state:
            params["state"] = state
        if integration_ids:
            ids = integration_ids if isinstance(integration_ids, (list, tuple, set)) else [integration_ids]
            params["integration_ids"] = ",".join(str(i) for i in ids)
        if name:
            params["name"] = name
        if visibility:
            params["visibility"] = visibility

        repos: list[dict] = []
        seen: set = set()
        page = 1
        while True:
            params["page"] = page
            data = self.client.get(self.PATH, params=dict(params))
            items = data.get("items", []) or []
            if not items:
                break
            # Pages can shift while we read them (seen live: one repo returned on two pages) —
            # keep one copy per id so a repo never looks like two.
            for r in items:
                rid = r.get("id")
                if rid is None or rid not in seen:
                    seen.add(rid)
                    repos.append(r)
            # Stop once every distinct repo is in. A duplicate means the list shifted and
            # a later repo was pushed to the next page, so raw item counts would stop early;
            # if repos disappear mid-read, the empty page above ends the loop instead.
            total = data.get("total")
            if isinstance(total, int) and not isinstance(total, bool) and len(repos) >= total:
                break
            page += 1
        return repos

    def set_state(self, repo_ids: list[int], state: str) -> dict:
        """
        Set repos to `monitored` or `not_monitored`, chunked at 100 per call.
        Returns {"applied": [...], "rejected": [{id, state, code, message}, ...],
                 "failed": [ids], "not_attempted": [ids], "error": Exception | None}.
        Sent with idempotent=True: re-applying a state is a no-op on the server.

        A call that errors (HTTP error, timeout, AmbiguousWriteError) stops the run: its
        chunk goes to `failed` (it may or may not have applied), later chunks to
        `not_attempted`, and `error` holds the exception. Chunks already applied are kept,
        so the caller can still report every repo's outcome.
        """
        if state not in SETTABLE_STATES:
            raise ValueError(f"state must be one of {SETTABLE_STATES}, got {state!r}")
        out = {"applied": [], "rejected": [], "failed": [], "not_attempted": [], "error": None}
        ids = list(dict.fromkeys(int(i) for i in repo_ids))
        for i in range(0, len(ids), MAX_PATCH_BATCH):
            chunk = ids[i:i + MAX_PATCH_BATCH]
            body = {"repositories": [{"id": rid, "state": state} for rid in chunk]}
            try:
                resp = self.client.patch(self.PATH, json=body, idempotent=True) or {}
            except Exception as e:
                out["error"] = e
                out["failed"] = chunk
                out["not_attempted"] = ids[i + MAX_PATCH_BATCH:]
                break
            out["applied"].extend(resp.get("applied", []) or [])
            out["rejected"].extend(resp.get("rejected", []) or [])
        return out

    def monitor(self, repo_ids: list[int]) -> dict:
        return self.set_state(repo_ids, "monitored")

    def unmonitor(self, repo_ids: list[int]) -> dict:
        return self.set_state(repo_ids, "not_monitored")
