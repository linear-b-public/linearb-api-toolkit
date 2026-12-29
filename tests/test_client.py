"""
tests/test_client.py
━━━━━━━━━━━━━━━━━━━━
Pillar: Security + Compliance
Tests for LinearBClient — the shared HTTP client used by all API modules.

Key invariants:
  - API key is always sent in the x-api-key header (never in the URL or body).
  - 4xx / 5xx responses raise HTTPError immediately.
  - Pagination stops correctly when a page is smaller than page_size.
  - wait_for_job raises RuntimeError on failure and polls until completion.
  - DELETE returns True only on 200/204.
"""

import pytest
import requests
from unittest.mock import MagicMock, patch, call
from linearb.client import LinearBClient


@pytest.fixture
def client():
    return LinearBClient("test-api-key-12345")


def make_response(status_code=200, json_data=None, ok=True):
    mock = MagicMock()
    mock.ok = ok
    mock.status_code = status_code
    mock.json.return_value = json_data or {}
    mock.text = str(json_data or {})
    if not ok:
        mock.raise_for_status.side_effect = requests.HTTPError(
            f"HTTP {status_code}", response=mock
        )
    else:
        mock.raise_for_status.return_value = None
    return mock


# ── Authentication ─────────────────────────────────────────────────────────────

class TestAuthentication:

    def test_api_key_set_in_session_header(self, client):
        """SECURITY: API key must be in the x-api-key header, not in URLs or body."""
        assert client.session.headers.get("x-api-key") == "test-api-key-12345"

    def test_content_type_is_json(self, client):
        assert client.session.headers.get("Content-Type") == "application/json"

    def test_api_key_not_in_base_url(self, client):
        """SECURITY: API key must never appear embedded in the BASE_URL."""
        assert "test-api-key" not in client.BASE_URL

    def test_different_keys_produce_different_clients(self):
        c1 = LinearBClient("key-one")
        c2 = LinearBClient("key-two")
        assert c1.session.headers["x-api-key"] != c2.session.headers["x-api-key"]


# ── Rate limit (429) handling ─────────────────────────────────────────────────

class TestRateLimitHandling:

    def test_retries_on_429_and_succeeds(self, client):
        """COMPLIANCE: 429 must trigger a retry, not an immediate failure."""
        rate_limited = make_response(429, ok=False)
        rate_limited.status_code = 429
        rate_limited.headers = {"Retry-After": "1"}
        rate_limited.raise_for_status = lambda: None  # don't raise on 429, let retry logic handle it

        ok_response = make_response(200, json_data={"items": []})

        responses = iter([rate_limited, ok_response])
        with patch.object(client.session, "request", side_effect=lambda *a, **kw: next(responses)), \
             patch("time.sleep") as mock_sleep:
            result = client.get("/api/v2/teams")

        assert result == {"items": []}
        mock_sleep.assert_called_once_with(1)  # waited Retry-After seconds

    def test_uses_retry_after_header_when_present(self, client):
        """Retry-After header value must be used as the sleep duration."""
        rate_limited = make_response(429, ok=False)
        rate_limited.status_code = 429
        rate_limited.headers = {"Retry-After": "45"}
        rate_limited.raise_for_status = lambda: None

        ok_response = make_response(200, json_data={})
        responses = iter([rate_limited, ok_response])

        with patch.object(client.session, "request", side_effect=lambda *a, **kw: next(responses)), \
             patch("time.sleep") as mock_sleep:
            client.get("/api/v2/teams")

        mock_sleep.assert_called_once_with(45)

    def test_falls_back_to_backoff_table_when_no_retry_after(self, client):
        """If Retry-After header is absent, use the built-in backoff table."""
        rate_limited = make_response(429, ok=False)
        rate_limited.status_code = 429
        rate_limited.headers = {}  # no Retry-After
        rate_limited.raise_for_status = lambda: None

        ok_response = make_response(200, json_data={})
        responses = iter([rate_limited, ok_response])

        with patch.object(client.session, "request", side_effect=lambda *a, **kw: next(responses)), \
             patch("time.sleep") as mock_sleep:
            client.get("/api/v2/teams")

        # First backoff entry is 60s
        mock_sleep.assert_called_once_with(60)

    def test_raises_after_max_retries_exhausted(self, client):
        """After MAX_RETRIES 429 responses, must raise RuntimeError."""
        rate_limited = make_response(429, ok=False)
        rate_limited.status_code = 429
        rate_limited.headers = {"Retry-After": "1"}
        rate_limited.raise_for_status = lambda: None

        with patch.object(client.session, "request", return_value=rate_limited), \
             patch("time.sleep"), \
             pytest.raises(RuntimeError, match="Rate limit"):
            client.get("/api/v2/teams")

    def test_non_429_errors_not_retried(self, client):
        """Plain 500 is not retried (only 429 and 502/503/504 are — Hardening H1)."""
        call_count = [0]

        def mock_request(*a, **kw):
            call_count[0] += 1
            return make_response(500, ok=False)

        with patch.object(client.session, "request", side_effect=mock_request), \
             pytest.raises(requests.HTTPError):
            client.get("/api/v2/teams")

        assert call_count[0] == 1  # called exactly once, no retry


# ── HTTP error handling ────────────────────────────────────────────────────────

class TestHttpErrorHandling:

    def test_raises_on_401_unauthorized(self, client):
        with patch.object(client.session, "request",
                          return_value=make_response(401, ok=False)):
            with pytest.raises(requests.HTTPError):
                client.get("/api/v2/teams")

    def test_raises_on_403_forbidden(self, client):
        with patch.object(client.session, "request",
                          return_value=make_response(403, ok=False)):
            with pytest.raises(requests.HTTPError):
                client.get("/api/v2/teams")

    def test_raises_on_404_not_found(self, client):
        with patch.object(client.session, "request",
                          return_value=make_response(404, ok=False)):
            with pytest.raises(requests.HTTPError):
                client.get("/api/v2/teams/999")

    def test_raises_on_500_server_error(self, client):
        with patch.object(client.session, "request",
                          return_value=make_response(500, ok=False)):
            with pytest.raises(requests.HTTPError):
                client.get("/api/v2/teams")

    def test_get_returns_json_on_success(self, client):
        data = {"items": [{"id": 1}], "total": 1}
        with patch.object(client.session, "request",
                          return_value=make_response(200, json_data=data)):
            result = client.get("/api/v2/teams")
        assert result == data

    def test_post_returns_json_on_success(self, client):
        data = {"job_id": "abc-123"}
        with patch.object(client.session, "request",
                          return_value=make_response(200, json_data=data)):
            result = client.post("/api/v2/teams", json=[{"name": "Backend"}])
        assert result["job_id"] == "abc-123"

    def test_delete_returns_true_on_200(self, client):
        with patch.object(client.session, "request",
                          return_value=make_response(200)):
            assert client.delete("/api/v2/teams/1") is True

    def test_delete_returns_true_on_204(self, client):
        resp = make_response(204)
        resp.status_code = 204
        with patch.object(client.session, "request", return_value=resp):
            assert client.delete("/api/v2/teams/1") is True

    def test_timeout_set_on_all_requests(self, client):
        """Compliance: all requests must have an explicit timeout to avoid hanging."""
        captured = []

        def capture_request(method, url, **kwargs):
            captured.append(kwargs.get("timeout"))
            return make_response(200, json_data={})

        with patch.object(client.session, "request", side_effect=capture_request):
            client.get("/api/v2/teams")

        assert captured[0] is not None, "Requests must have an explicit timeout"
        # timeout may be an int or a (connect, read) tuple — both must be positive
        t = captured[0]
        if isinstance(t, tuple):
            assert all(v > 0 for v in t), f"All timeout values must be positive, got {t}"
        else:
            assert t > 0, f"Timeout must be positive, got {t}"


# ── Pagination ─────────────────────────────────────────────────────────────────

class TestPaginate:

    def test_yields_all_items_across_multiple_pages(self, client):
        page1 = {"items": [{"id": 1}, {"id": 2}]}
        page2 = {"items": [{"id": 3}]}
        page3 = {"items": []}            # end is signalled by an empty page (Hardening H3)
        pages = iter([page1, page2, page3])

        with patch.object(client, "get", side_effect=lambda *a, **kw: next(pages)):
            items = list(client.paginate("/api/v2/teams", page_size=2))

        assert [i["id"] for i in items] == [1, 2, 3]

    def test_short_page_does_not_end_pagination(self, client):
        """Hardening F4: a page shorter than page_size is NOT the end — the server
        may cap page size below the request. Only an empty page (or total) ends it."""
        pages = iter([{"items": [{"id": 1}]}, {"items": [{"id": 2}]}, {"items": []}])
        with patch.object(client, "get", side_effect=lambda *a, **kw: next(pages)):
            items = list(client.paginate("/api/v2/teams", page_size=50))
        assert [i["id"] for i in items] == [1, 2]

    def test_repeated_page_does_not_loop_forever(self, client):
        """If the server ignores offset, stop instead of looping."""
        with patch.object(client, "get", return_value={"items": [{"id": 1}]}):
            items = list(client.paginate("/api/v2/teams", page_size=50))
        assert len(items) == 1

    def test_pages_sharing_a_first_item_are_both_returned(self, client):
        """The repeat guard compares whole pages, so two
        different pages that start with the same item are not mistaken for a loop."""
        pages = iter([{"items": [{"id": 1}, {"id": 2}]},
                      {"items": [{"id": 1}, {"id": 3}]},
                      {"items": []}])
        with patch.object(client, "get", side_effect=lambda *a, **kw: next(pages)):
            items = list(client.paginate("/api/v2/teams", page_size=2))
        assert [i["id"] for i in items] == [1, 2, 1, 3]

    def test_stops_on_empty_page(self, client):
        with patch.object(client, "get", return_value={"items": []}):
            items = list(client.paginate("/api/v2/teams"))
        assert items == []

    def test_uses_offset_correctly(self, client):
        """Each page request must include the correct offset."""
        offsets = []

        def capture_get(path, params=None):
            offsets.append((params or {}).get("offset", 0))
            return {"items": [{"id": 1}, {"id": 2}]} if offsets[-1] == 0 else {"items": []}

        with patch.object(client, "get", side_effect=capture_get):
            list(client.paginate("/api/v2/teams", page_size=2))

        assert offsets[0] == 0
        assert offsets[1] == 2

    def test_page_size_passed_as_param(self, client):
        """page_size must be included in the request params."""
        params_seen = []

        def capture_get(path, params=None):
            params_seen.append(params or {})
            return {"items": []}

        with patch.object(client, "get", side_effect=capture_get):
            list(client.paginate("/api/v2/teams", page_size=25))

        assert params_seen[0].get("page_size") == 25


# ── Job polling ────────────────────────────────────────────────────────────────

class TestWaitForJob:

    def test_returns_on_completed_status(self, client):
        with patch.object(client, "get",
                          return_value={"status": "completed", "message": ""}), \
             patch("time.sleep"):
            client.wait_for_job("job-123")  # must not raise

    def test_returns_final_status(self, client):
        done = {"status": "completed", "summary": {"total": 2, "successful": 2, "failed": 0}}
        with patch.object(client, "get", return_value=done), patch("time.sleep"):
            assert client.wait_for_job("job-1") == done

    def test_completed_with_rejected_items_warns_per_item(self, client, caplog):
        """a rejected team name still ends in status 'completed'."""
        done = {"status": "completed",
                "message": "Bulk teams creation completed: 0 of 1 teams created successfully. 1 failed.",
                "summary": {"total": 1, "successful": 0, "failed": 1},
                "errors": [{"name": "Bad\u200cName",
                            "error": "Invalid input: Name contains invalid control or formatting characters"}]}
        with patch.object(client, "get", return_value=done), patch("time.sleep"):
            assert client.wait_for_job("job-2", description="Team creation") == done   # no raise
        assert "Team creation completed with 1 of 1 item(s) rejected" in caplog.text
        assert "invalid control or formatting characters" in caplog.text
        assert "✓ Team creation completed" not in caplog.text

    def test_raises_runtime_error_on_failed_status(self, client):
        with patch.object(client, "get",
                          return_value={"status": "failed", "message": "validation error"}), \
             patch("time.sleep"):
            with pytest.raises(RuntimeError, match="failed"):
                client.wait_for_job("job-456")

    def test_polls_multiple_times_until_complete(self, client):
        responses = [
            {"status": "pending", "message": ""},
            {"status": "pending", "message": ""},
            {"status": "completed", "message": ""},
        ]
        idx = [0]

        def mock_get(path, params=None):
            r = responses[idx[0]]
            idx[0] += 1
            return r

        with patch.object(client, "get", side_effect=mock_get), \
             patch("time.sleep") as mock_sleep:
            client.wait_for_job("job-789", poll_interval=5)

        assert mock_sleep.call_count == 2
        mock_sleep.assert_called_with(5)

    def test_error_message_included_in_exception(self, client):
        with patch.object(client, "get",
                          return_value={"status": "failed", "message": "quota exceeded"}), \
             patch("time.sleep"):
            with pytest.raises(RuntimeError, match="quota exceeded"):
                client.wait_for_job("job-000")

    def test_polls_correct_job_endpoint(self, client):
        """Compliance: job polling must use the correct API path."""
        paths = []

        def capture_get(path, params=None):
            paths.append(path)
            return {"status": "completed"}

        with patch.object(client, "get", side_effect=capture_get), \
             patch("time.sleep"):
            client.wait_for_job("my-job-id-999")

        assert any("my-job-id-999" in p for p in paths)
