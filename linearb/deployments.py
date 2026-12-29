"""
LinearB Deployments API
https://docs.linearb.io/api-deployments/

Endpoints
─────────
  POST /api/v1/deployments   create a deployment event
  GET  /api/v1/deployments   list deployments
"""

from __future__ import annotations

from .client import LinearBClient


class DeploymentsAPI:
    PATH = "/api/v1/deployments"

    def __init__(self, client: LinearBClient):
        self.client = client

    def create(
        self,
        repo_url: str,
        ref_name: str,
        timestamp: str = None,
        stage: str = None,
        services: list[str] = None,
    ) -> dict:
        """
        Report a deployment event to LinearB.

        repo_url   must end with .git (e.g. https://github.com/org/repo.git)
        ref_name   commit SHA or tag (5-40 chars)
        timestamp  ISO 8601 (optional — defaults to now)
        stage      custom pre-deployment stage key (optional, lowercase)
        services   list of LinearB service names (optional)
        """
        body = {"repo_url": repo_url, "ref_name": ref_name}
        if timestamp:
            body["timestamp"] = timestamp
        if stage:
            body["stage"] = stage
        if services:
            body["services"] = services
        return self.client.post(self.PATH, json=body)

    def list(
        self,
        repository_id: int = None,
        after: str = None,
        before: str = None,
        commit_sha: str = None,
        stage: str = None,
        limit: int = 10,
        sort_dir: str = "desc",
    ) -> dict:
        params = {"limit": limit, "sort_dir": sort_dir}
        if repository_id:
            params["repository_id"] = repository_id
        if after:
            params["after"] = after
        if before:
            params["before"] = before
        if commit_sha:
            params["commit_sha"] = commit_sha
        if stage:
            params["stage"] = stage
        return self.client.get(self.PATH, params=params)
