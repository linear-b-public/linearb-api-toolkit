"""
LinearB Services API
https://docs.linearb.io/api-services/

Endpoints
─────────
  GET    /api/v1/services              list all services
  GET    /api/v1/services/{id}         get one service
  POST   /api/v1/services             bulk create services
  PUT    /api/v1/services/{id}         update a service
  DELETE /api/v1/services/{id}         delete a service
"""

from __future__ import annotations

from .client import LinearBClient


class ServicesAPI:
    PATH = "/api/v1/services"

    def __init__(self, client: LinearBClient):
        self.client = client

    def list(self, repository_id: int = None) -> list[dict]:
        params = {}
        if repository_id:
            params["repository_id"] = repository_id
        data = self.client.get(self.PATH, params=params or None)
        return data.get("items", [])

    def get(self, service_id: int) -> dict:
        return self.client.get(f"{self.PATH}/{service_id}")

    def create(self, services: list[dict]) -> dict:
        """
        Bulk create services.

        Each dict:
          name         (string)
          repositories ([{"url": "https://...", "paths": ["src/fe", "lib/be"]}])
        """
        return self.client.post(self.PATH, json={"services": services})

    def update(self, service_id: int, name: str, repositories: list[dict]) -> dict:
        return self.client.put(
            f"{self.PATH}/{service_id}",
            json={"name": name, "repositories": repositories},
        )

    def delete(self, service_id: int) -> bool:
        return self.client.delete(f"{self.PATH}/{service_id}")
