"""
tests/test_connector.py
━━━━━━━━━━━━━━━━━━━━━━━
Pillar: Compliance + Security
Tests for BaseConnector — the abstract base shared by all metric connectors.

Key invariants:
  - run() always calls fetch → transform → push in that exact order.
  - push() returns accurate success/failure counts.
  - push() handles HTTP errors gracefully — one failure doesn't abort the rest.
  - API key is transmitted in the x-api-key header, never in the URL or body.
  - API key never appears in log output.
  - DryRunConnector skips push() entirely.
"""

import pytest
import requests
from unittest.mock import MagicMock, patch, call
from base.connector import BaseConnector


# ── Concrete test implementation ───────────────────────────────────────────────

class StubConnector(BaseConnector):
    """Minimal concrete connector for testing. All behaviour is controllable."""
    SOURCE_NAME = "stub"

    def __init__(self, config=None, linearb_api_key="test-key",
                 fetch_result=None, transform_result=None):
        super().__init__(config or {}, linearb_api_key)
        self._fetch_result = fetch_result or []
        self._transform_result = transform_result or []

    def fetch_metrics(self):
        return self._fetch_result

    def transform(self, raw):
        return self._transform_result


def make_payload(metric="test_metric", value="42"):
    return {
        "metric_name": metric,
        "value": value,
        "entity": {"repo_url": "https://github.com/test/repo"},
    }


def make_ok_response():
    resp = MagicMock()
    resp.status_code = 200
    resp.json.return_value = {"metric_uuid": "uuid-001"}
    resp.raise_for_status.return_value = None
    return resp


def make_error_response(status_code=500):
    resp = MagicMock()
    resp.status_code = status_code
    resp.text = f"HTTP {status_code} error"
    error = requests.HTTPError(f"{status_code} Error")
    error.response = resp
    resp.raise_for_status.side_effect = error
    return resp


# ── run() orchestration order ──────────────────────────────────────────────────

class TestRunOrchestration:

    def test_run_calls_fetch_transform_push_in_order(self):
        """COMPLIANCE: orchestration order must be fetch → transform → push, always."""
        call_order = []
        connector = StubConnector()

        connector.fetch_metrics = lambda: (call_order.append("fetch"), [{"raw": True}])[1]
        connector.transform = lambda raw: (call_order.append("transform"), [make_payload()])[1]
        connector.push = lambda payloads: (call_order.append("push"), {"success": 1, "failed": 0})[1]

        connector.run()
        assert call_order == ["fetch", "transform", "push"]

    def test_run_passes_fetch_result_to_transform(self):
        raw_data = [{"project": "x", "metric": "bugs", "value": "3"}]
        received = []
        connector = StubConnector(fetch_result=raw_data)
        connector.transform = lambda raw: (received.append(raw), [])[1]
        with patch("requests.post", return_value=make_ok_response()):
            connector.run()
        assert received[0] == raw_data

    def test_run_passes_transform_result_to_push(self):
        payloads = [make_payload("my_metric", "99")]
        pushed = []
        connector = StubConnector(transform_result=payloads)
        connector.push = lambda p: (pushed.append(p), {"success": 1, "failed": 0})[1]
        connector.run()
        assert pushed[0] == payloads

    def test_run_returns_summary_dict(self):
        connector = StubConnector(transform_result=[make_payload()])
        with patch("requests.post", return_value=make_ok_response()):
            result = connector.run()
        assert "success" in result
        assert "failed" in result

    def test_run_re_raises_on_fetch_exception(self):
        connector = StubConnector()
        connector.fetch_metrics = MagicMock(side_effect=RuntimeError("network down"))
        with pytest.raises(RuntimeError, match="network down"):
            connector.run()


# ── push() behaviour ──────────────────────────────────────────────────────────

class TestPush:

    def test_push_returns_correct_success_count(self):
        connector = StubConnector(linearb_api_key="key")
        payloads = [make_payload("m1"), make_payload("m2"), make_payload("m3")]
        with patch("requests.post", return_value=make_ok_response()):
            result = connector.push(payloads)
        assert result["success"] == 3
        assert result["failed"] == 0

    def test_push_counts_failures_correctly(self):
        connector = StubConnector(linearb_api_key="key")
        payloads = [make_payload("ok"), make_payload("bad")]
        responses = [make_ok_response(), make_error_response(500)]
        with patch("requests.post", side_effect=responses):
            result = connector.push(payloads)
        assert result["success"] == 1
        assert result["failed"] == 1

    def test_push_continues_after_one_failure(self):
        """Compliance: one failed push must not abort the remaining payloads."""
        connector = StubConnector(linearb_api_key="key")
        payloads = [make_payload("bad"), make_payload("ok"), make_payload("ok")]
        responses = [make_error_response(500), make_ok_response(), make_ok_response()]
        with patch("requests.post", side_effect=responses) as mock_post:
            result = connector.push(payloads)
        assert mock_post.call_count == 3
        assert result["success"] == 2
        assert result["failed"] == 1

    def test_push_handles_non_http_exception(self):
        """Ease of use: unexpected errors (e.g. timeout) are counted as failures, not raised."""
        connector = StubConnector(linearb_api_key="key")
        with patch("requests.post", side_effect=ConnectionError("timed out")):
            result = connector.push([make_payload()])
        assert result["failed"] == 1
        assert result["success"] == 0

    def test_push_empty_payload_list_returns_zero_counts(self):
        connector = StubConnector(linearb_api_key="key")
        result = connector.push([])
        assert result == {"success": 0, "failed": 0}

    def test_push_sets_default_timestamp(self):
        """push() should set a timestamp if not already present in the payload."""
        connector = StubConnector(linearb_api_key="key")
        payload = make_payload()
        assert "timestamp" not in payload
        with patch("requests.post", return_value=make_ok_response()):
            connector.push([payload])
        assert "timestamp" in payload

    def test_push_sets_default_source(self):
        connector = StubConnector(linearb_api_key="key")
        payload = make_payload()
        assert "source" not in payload
        with patch("requests.post", return_value=make_ok_response()):
            connector.push([payload])
        assert payload["source"] == "stub"

    def test_push_does_not_override_existing_source(self):
        connector = StubConnector(linearb_api_key="key")
        payload = {**make_payload(), "source": "custom_source"}
        with patch("requests.post", return_value=make_ok_response()):
            connector.push([payload])
        assert payload["source"] == "custom_source"


# ── Security: API key handling ─────────────────────────────────────────────────

class TestPushSecurity:

    def test_api_key_sent_in_header_not_url(self):
        """SECURITY: API key must be in headers, never embedded in the request URL."""
        connector = StubConnector(linearb_api_key="secret-key-xyz")
        captured_calls = []

        def capture_post(url, json=None, headers=None, timeout=None):
            captured_calls.append({"url": url, "headers": headers})
            return make_ok_response()

        with patch("requests.post", side_effect=capture_post):
            connector.push([make_payload()])

        assert captured_calls, "requests.post was not called"
        call_data = captured_calls[0]
        assert "secret-key-xyz" not in call_data["url"]
        assert call_data["headers"].get("x-api-key") == "secret-key-xyz"

    def test_api_key_not_in_log_output(self, capsys):
        """SECURITY: API key must never appear in stdout or stderr log output."""
        connector = StubConnector(linearb_api_key="ultra-secret-key-do-not-log")
        with patch("requests.post", return_value=make_ok_response()):
            connector.push([make_payload()])
        out, err = capsys.readouterr()
        assert "ultra-secret-key-do-not-log" not in out
        assert "ultra-secret-key-do-not-log" not in err

    def test_push_timeout_is_always_set(self):
        """SECURITY/Compliance: every push request must have a timeout to avoid indefinite hangs."""
        connector = StubConnector(linearb_api_key="key")
        timeouts = []

        def capture_post(url, json=None, headers=None, timeout=None):
            timeouts.append(timeout)
            return make_ok_response()

        with patch("requests.post", side_effect=capture_post):
            connector.push([make_payload()])

        assert timeouts[0] is not None
        assert timeouts[0] > 0


# ── DryRunConnector ────────────────────────────────────────────────────────────

class TestDryRunConnector:
    """
    DryRunConnector wraps a connector and skips push().
    It currently calls fetch/transform directly rather than wrapping run().
    These tests verify the current behaviour and document the known limitation.
    """

    def test_dryrun_does_not_call_push(self):
        from run import DryRunConnector
        inner = StubConnector(transform_result=[make_payload()])
        inner.push = MagicMock()
        dry = DryRunConnector(inner)
        dry.run()
        inner.push.assert_not_called()

    def test_dryrun_calls_fetch_and_transform(self):
        from run import DryRunConnector
        inner = StubConnector(
            fetch_result=[{"raw": True}],
            transform_result=[make_payload()],
        )
        inner.fetch_metrics = MagicMock(return_value=[{"raw": True}])
        inner.transform = MagicMock(return_value=[make_payload()])
        dry = DryRunConnector(inner)
        dry.run()
        inner.fetch_metrics.assert_called_once()
        inner.transform.assert_called_once()

    def test_dryrun_returns_summary_with_no_failures(self):
        from run import DryRunConnector
        inner = StubConnector(transform_result=[make_payload(), make_payload()])
        dry = DryRunConnector(inner)
        result = dry.run()
        assert result["failed"] == 0
        assert result["success"] == 2
