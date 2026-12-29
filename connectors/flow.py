"""
Flow (Appfire) API client — source connector for migration.

Pulls teams, users, and team memberships from a Flow workspace via the
customer API and returns them as plain Python lists ready for transform.

API reference:
  https://appfire.atlassian.net/wiki/spaces/FD/pages/1802600473/Customer+API+references

Auth: Bearer token (Flow API key from Settings → API Keys)
Base: https://<workspace>.appfireflow.com/v3/customer/core/
"""

from __future__ import annotations

import logging
import time

import requests

logger = logging.getLogger(__name__)

# Max page size Flow accepts
_PAGE_SIZE = 1000


class FlowAuthError(Exception):
    """Raised when Flow returns 401/403 — bad key or insufficient permissions."""


class FlowClient:
    """
    Thin HTTP client for the Flow customer API.

    Usage:
        client = FlowClient(workspace="mycompany", api_key="...")
        client.validate()          # fail fast on bad credentials
        teams       = client.get_teams()
        users       = client.get_users()
        memberships = client.get_memberships()
    """

    def __init__(self, workspace: str, api_key: str):
        self._base = (
            f"https://{workspace}.appfireflow.com/v3/customer/core"
        )
        self._session = requests.Session()
        self._session.headers.update(
            {
                "Authorization": f"Bearer {api_key}",
                "Accept": "application/json",
            }
        )

    # ── Low-level ─────────────────────────────────────────────────────────────

    MAX_RETRIES = 5
    _BACKOFF = [5, 10, 30, 60, 120]

    def _get(self, url: str, params: dict | None = None) -> dict:
        """GET a URL (absolute) with retry on 429."""
        for attempt in range(self.MAX_RETRIES):
            resp = self._session.get(url, params=params, timeout=(10, 30))

            if resp.status_code == 429:
                wait = int(
                    resp.headers.get("Retry-After", self._BACKOFF[attempt])
                )
                logger.warning(
                    f"  ⏳ Flow rate limited — waiting {wait}s "
                    f"[attempt {attempt + 1}/{self.MAX_RETRIES}]"
                )
                time.sleep(wait)
                continue

            if resp.status_code in (401, 403):
                raise FlowAuthError(
                    f"Flow API returned {resp.status_code} — check your API key "
                    "and workspace ID."
                )

            resp.raise_for_status()
            return resp.json()

        raise RuntimeError(
            f"Flow API rate limit not cleared after {self.MAX_RETRIES} retries"
        )

    def _paginate(self, path: str, params: dict | None = None) -> list[dict]:
        """
        Follow Flow's cursor pagination (next URL) and return all results.

        Flow response envelope: { count, next, previous, results[] }
        """
        params = dict(params or {})
        params["limit"] = _PAGE_SIZE
        url = f"{self._base}{path}"
        results: list[dict] = []

        while url:
            data = self._get(url, params=params)
            batch = data.get("results", [])
            results.extend(batch)
            url = data.get("next")  # absolute URL or None
            params = {}             # params are baked into `next` URL

            logger.info(
                f"  ↻ Fetched {len(results):,} / {data.get('count', '?')} records "
                f"from {path}"
            )

        return results

    # ── Public helpers ────────────────────────────────────────────────────────

    def validate(self) -> None:
        """
        Perform a cheap health-check GET.
        Raises FlowAuthError on 401/403, RuntimeError on other failures.
        """
        logger.info("  Validating Flow API credentials…")
        self._get(f"{self._base}/users/", params={"limit": 1})
        logger.info("  ✓ Flow API credentials valid")

    def get_counts(self) -> tuple[int, int]:
        """
        Return (team_count, user_count) via two cheap non-paginated calls.

        IMPORTANT: uses _get() directly — NOT _paginate(), which overrides limit
        to 1000 regardless of what you pass. Reads the 'count' field from the
        Flow response envelope { count, next, previous, results[] }.
        """
        teams_data = self._get(f"{self._base}/teams/", params={"limit": 1})
        users_data = self._get(f"{self._base}/users/", params={"limit": 1})
        return teams_data.get("count", 0), users_data.get("count", 0)

    def get_teams(self) -> list[dict]:
        """
        Return all teams in the workspace.

        Key fields used downstream:
          id          (int)    — unique team ID in Flow
          name        (str)    — team display name
          parent      (int|None) — parent team ID (null for root teams)
          ancestors   (list)   — list of ancestor IDs (root → parent)
          description (str)    — not imported to LinearB; written to log
          visibility  (str)    — "SHOW" or "HIDE"
        """
        logger.info("  Fetching Flow teams…")
        teams = self._paginate("/teams/")
        logger.info(f"  ✓ {len(teams):,} teams fetched from Flow")
        return teams

    def get_users(self) -> list[dict]:
        """
        Return all users in the workspace.

        Key fields used downstream:
          id    (int) — Flow user ID (apex_user ID)
          name  (str) — display name
          email (str) — may be null for SSO-only accounts
        """
        logger.info("  Fetching Flow users…")
        users = self._paginate("/users/", params={"fields": "id,name,email"})
        logger.info(f"  ✓ {len(users):,} users fetched from Flow")
        return users

    def get_memberships(self) -> list[dict]:
        """
        Return all team membership records.

        Key fields used downstream:
          team        (dict) — { id, name }
          apex_user   (dict) — { id, name, email }
          membership_type (str) — "contributor" or "manager"; logged but not imported
        """
        logger.info("  Fetching Flow team memberships…")
        memberships = self._paginate("/team_membership/")
        logger.info(f"  ✓ {len(memberships):,} memberships fetched from Flow")
        return memberships
