"""
LinearB Git Configuration — team git scope
https://public-api.linearb.io/docs  (tag: Git Configuration)

  GET    /api/v1/git/config/teams/{team_id}/scope            repos + services assigned to the team itself
  PATCH  /api/v1/git/config/teams/{team_id}/scope?mode=add   add ids to the scope, remove none

Only monitored repositories can be in a scope. A write that refers to a repo that is
not found or not monitored is refused as a whole (HTTP 400) and changes nothing.
Scope assigned to descendant teams is not included in a team's GET.

Only the additive write is wrapped on purpose: the toolkit never replaces or clears a
team's scope (same rule as memberships — always diff, never replace).
"""

from __future__ import annotations

from .client import LinearBClient


class TeamGitScopeAPI:
    PATH = "/api/v1/git/config/teams/{team_id}/scope"

    def __init__(self, client: LinearBClient):
        self.client = client

    def get(self, team_id: int) -> dict:
        return self.client.get(self.PATH.format(team_id=int(team_id))) or {}

    def repository_ids(self, team_id: int) -> set[int]:
        return {int(r["id"]) for r in (self.get(team_id).get("repositories") or []) if r.get("id")}

    def add_repositories(self, team_id: int, repo_ids: list[int]) -> dict:
        """Add repos to the team's own git scope. Re-sending is a no-op, so it is idempotent."""
        ids = list(dict.fromkeys(int(i) for i in repo_ids))
        return self.client.patch(self.PATH.format(team_id=int(team_id)),
                                 json={"repository_ids": ids},
                                 params={"mode": "add"}, idempotent=True)
