"""
LinearB Integrations API
https://public-api.linearb.io/docs  (tag: Integrations)

  GET /api/v1/integrations   list the org's integrations (live ones unless include_invalid)
                             filters: type (pm, git, ai, messaging, sso), provider — comma lists

Git integration ids are what the git repository endpoints take as `integration_ids`.
"""

from __future__ import annotations

from .client import LinearBClient


class IntegrationsAPI:
    PATH = "/api/v1/integrations"

    def __init__(self, client: LinearBClient):
        self.client = client

    def list(self, type: str = None, provider: str = None, include_invalid: bool = False) -> list[dict]:
        params = {}
        if type:
            params["type"] = type
        if provider:
            params["provider"] = provider
        if include_invalid:
            params["include_invalid"] = "true"
        data = self.client.get(self.PATH, params=params or None) or {}
        return data.get("items", []) or []

    def list_git(self) -> list[dict]:
        return self.list(type="git")
