"""
LinearB Teams V2 API
https://docs.linearb.io/api-teams-v2/

Endpoints covered
─────────────────
  GET    /api/v2/teams                          list / search teams
  POST   /api/v2/teams                          create teams (async → job_id)
  PATCH  /api/v2/teams/{team_id}                update a team
  DELETE /api/v2/teams/{team_id}                delete a team
  GET    /api/v2/teams/{team_id}/members        get members
  POST   /api/v2/teams/{team_id}/members        set members (replaces all)
  PATCH  /api/v2/teams/{team_id}/members        add members (non-destructive)
  DELETE /api/v2/teams/{team_id}/members/{uid}  remove one member
"""

from __future__ import annotations
from typing import Iterator

from .client import LinearBClient
from .identities import clean_team_name


def _clean_payload(team: dict) -> dict:
    """Copy of a create/update body with `name` / `parent_team` cleaned (see clean_team_name)."""
    out = dict(team)
    for key in ("name", "parent_team"):
        if isinstance(out.get(key), str):
            out[key] = clean_team_name(out[key])
    return out

RANDOM_COLORS = [
    "#FF5733", "#1E90FF", "#28a745", "#800080", "#FFA500", "#00CED1",
    "#E84393", "#3B48B3", "#F5A623", "#7B68EE", "#20B2AA", "#DC143C",
]


class TeamsAPI:
    PATH = "/api/v2/teams"

    def __init__(self, client: LinearBClient):
        self.client = client

    # ── Teams CRUD ────────────────────────────────────────────────────────────

    def list(
        self,
        search_term: str = None,
        nonmerged_members_only: bool = False,
        page_size: int = None,          # None = PAGE_SIZE_LIMITS (49)
    ) -> Iterator[dict]:
        """Yield all teams. Handles pagination automatically."""
        params = {"nonmerged_members_only": nonmerged_members_only}
        if search_term:
            params["search_term"] = search_term
        yield from self.client.paginate(self.PATH, params=params, page_size=page_size)

    def find_by_name(self, name: str) -> dict | None:
        """Return the first team whose name matches exactly (case-insensitive), or None."""
        name = clean_team_name(name)
        for team in self.list(search_term=name):
            if team["name"].lower() == name.lower():
                return team
        return None

    def create(self, teams: list[dict]) -> dict:
        """
        Create one or more teams (async — returns job_id, not team objects).

        Each dict supports:
          name (required, 3-100 chars, starts with a letter)
          parent_team   (string — name of parent team)
          initials      (1-3 chars)
          color         (#RGB or #RRGGBB, default #348B83)
        """
        # Invisible formatting characters make LinearB reject the team inside
        # the async job (no HTTP error) — clean them here for every caller.
        return self.client.post(self.PATH, json=[_clean_payload(t) for t in teams])

    def create_and_wait(self, teams: list[dict]) -> dict:
        """
        Create teams and block until the async job completes. Returns the final
        job status (incl. `summary` and per-item `errors`); items the job
        rejected are logged as warnings by wait_for_job.
        """
        result = self.create(teams)
        return self.client.wait_for_job(result["job_id"], description="Team creation", items=len(teams))

    def update(self, team_id: int, **fields) -> dict:
        """
        Update a team by ID.
        Accepted fields: name, parent_team, initials, color.
        Only pass fields you want to change.
        """
        # Absolute field values: safe to re-send if the response was lost
        return self.client.patch(f"{self.PATH}/{team_id}", json=_clean_payload(fields), idempotent=True)

    def delete(self, team_id: int) -> bool:
        return self.client.delete(f"{self.PATH}/{team_id}")

    # ── Members ───────────────────────────────────────────────────────────────

    def get_members(self, team_id: int) -> dict:
        return self.client.get(f"{self.PATH}/{team_id}/members")

    def set_members(
        self,
        team_id: int,
        user_ids: list[dict] = None,
        emails: list[dict] = None,
    ) -> dict:
        """
        Replace all team members (destructive).
        user_ids: [{"id": 123, "joined_at": "2024-01-01"}, ...]
        emails:   [{"email": "user@example.com", "joined_at": "2024-01-01"}, ...]
        joined_at is optional in both cases.
        """
        body = {}
        if user_ids:
            body["user_ids"] = user_ids
        if emails:
            body["emails"] = emails
        return self.client.post(f"{self.PATH}/{team_id}/members", json=body)

    def add_members(
        self,
        team_id: int,
        user_ids: list[dict] = None,
        emails: list[dict] = None,
        idempotent: bool = False,
    ) -> dict:
        """
        Add members without removing existing ones (non-destructive).
        Same shape as set_members.

        Re-sending an existing member with a new joined_at updates that
        membership's date in place.
        Pass idempotent=True when the exact payload is safe to re-send, so
        transient 5xx/timeouts are retried instead of raising AmbiguousWriteError.
        """
        body = {}
        if user_ids:
            body["user_ids"] = user_ids
        if emails:
            body["emails"] = emails
        return self.client.patch(
            f"{self.PATH}/{team_id}/members", json=body, idempotent=idempotent
        )

    def remove_member(self, team_id: int, user_id_or_email: str) -> bool:
        """Remove a single member by user ID (int) or email address (string)."""
        return self.client.delete(
            f"{self.PATH}/{team_id}/members/{user_id_or_email}"
        )
