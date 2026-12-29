"""
LinearB Users API
https://docs.linearb.io/api-users/

Endpoints
─────────
  GET    /api/v1/users            search / list users
  POST   /api/v1/users            create users (async → job_id)
  PATCH  /api/v1/users/{user_id}  update a user
  DELETE /api/v1/users/{user_id}  delete a user
  POST   /api/v1/users/{user_id}/primary-user  set the primary merged identity
  POST   /api/v1/users/{user_id}/unmerge       split identities out (irreversible via API)
"""

from __future__ import annotations
from typing import Iterator

from .client import LinearBClient


class UsersAPI:
    PATH          = "/api/v1/users"

    def __init__(self, client: LinearBClient):
        self.client = client

    def find_by_email(self, email: str) -> dict | None:
        """
        Look up a single user by email. Returns the user dict or None.
        Also returns current team_membership so callers can diff it.
        """
        data = self.client.get(
            self.PATH,
            params={"search_by_field": "email", "search_term": email, "page_size": 1},
        )
        items = data.get("items", [])
        return items[0] if items else None

    def list(
        self,
        search_term: str = None,
        search_by_field: str = "email",
        user_role: str = None,
        order_by: str = "name",
        order_dir: str = "ASC",
        page_size: int = None,          # None = endpoint max (1,000)
        include_deleted: bool = False,
    ) -> Iterator[dict]:
        """Yield all users. Handles pagination automatically."""
        params = {
            "order_by":  order_by,
            "order_dir": order_dir,
            "search_by_field": search_by_field,
        }
        if search_term:
            params["search_term"] = search_term
        if user_role:
            params["user_role"] = user_role
        if include_deleted:
            # Try common param names — LinearB may support one of these
            params["include_deleted"] = "true"
        yield from self.client.paginate(self.PATH, params=params, page_size=page_size)

    def create_and_wait(self, users: list[dict]) -> dict:
        """
        Create users and block until the async job completes. Returns the final
        job status (incl. `summary` and per-item `errors`); items the job
        rejected are logged as warnings by wait_for_job.
        """
        result = self.create(users)
        return self.client.wait_for_job(result["job_id"], description="User creation", items=len(users))

    def create(self, users: list[dict]) -> dict:
        """
        Create one or more users (async — returns job_id).

        Each dict supports:
          name  (required)
          email (required)
          permission.role          (admin | editor | viewer | basic)
          permission.team_scopes   (list of team names)
          view_dev_coaching        (bool)
          team_membership          ([{"name": "...", "joined_at": "yyyy-mm-dd"}])
          custom_info.extra_emails (list of strings)
          custom_info.extra_ids    (list of strings)
        """
        return self.client.post(self.PATH, json=users)

    def update(self, user_id: int, **fields) -> dict:
        """Update a user. Only pass fields you want to change."""
        # Absolute field values: safe to re-send if the response was lost
        return self.client.patch(f"{self.PATH}/{user_id}", json=fields, idempotent=True)

    def delete(self, user_id: int) -> bool:
        return self.client.delete(f"{self.PATH}/{user_id}")

    def set_primary(self, user_id: int, primary_user_id: int) -> dict:
        """
        Make one of the identities merged under `user_id` its primary.

        `primary_user_id` is the identity's `origin_id` (from connected_users),
        and must already be merged under the user.

        Not idempotent: on success the unified user's id becomes
        `primary_user_id`, so `/users/{user_id}` no longer exists and a re-send
        after a lost response would fail even though the change was applied.
        The client raises AmbiguousWriteError instead; callers verify by
        re-reading users (a user whose id is `primary_user_id` means it worked).
        """
        return self.client.post(
            f"{self.PATH}/{user_id}/primary-user",
            json={"primary_user": primary_user_id},
        )

    def unmerge(self, user_id: int, user_ids: list[int]) -> dict:
        """
        Split identities (their `origin_id`s, max 100) out of unified user
        `user_id`; each becomes a standalone user. The primary can't be
        unmerged — set a new primary first.

        Irreversible through the public API: there is no merge endpoint, and
        set_primary refuses an identity that isn't already in the group. Only
        the LinearB UI can merge them back.

        Not idempotent: re-sending after a lost response fails, so the client
        raises AmbiguousWriteError instead and the caller re-reads state.
        """
        return self.client.post(f"{self.PATH}/{user_id}/unmerge", json={"users": list(user_ids)})
