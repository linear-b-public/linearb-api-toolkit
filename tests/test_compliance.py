"""
tests/test_compliance.py
━━━━━━━━━━━━━━━━━━━━━━━━
Pillar: Compliance
Tests that enforce dry-run-first behaviour for all destructive operations.

Key invariants:
  - dry_run=True MUST be called BEFORE dry_run=False in every destructive flow.
  - Only the exact string "yes" triggers a real API call — all other inputs cancel.
  - An invalid CSV must block both the dry-run AND the real call.
  - A missing file must block all API calls.
  - An empty path input returns cleanly to the menu without crashing.
  - Health check makes read-only calls only (list, never delete/create/patch).
"""

import csv
import pytest
from unittest.mock import patch, MagicMock, call
from wizard import (
    _do_bulk_team_upload,
    _do_bulk_user_delete,
    _do_health_check,
)


# ── Helpers ────────────────────────────────────────────────────────────────────

def write_valid_team_csv(tmp_path):
    path = tmp_path / "teams.csv"
    path.write_text("name,email,team\nAlice Smith,alice@company.com,Backend\n")
    return str(path)


def write_valid_user_csv(tmp_path):
    path = tmp_path / "users.csv"
    path.write_text("email\nalice@company.com\n")
    return str(path)


def write_invalid_csv(tmp_path, name="bad.csv"):
    path = tmp_path / name
    path.write_text("wrong_column\nsome_value\n")
    return str(path)


# ── Bulk team upload ───────────────────────────────────────────────────────────

class TestBulkTeamUploadCompliance:

    def test_dry_run_called_before_real_upload(self, tmp_path):
        """COMPLIANCE: dry_run=True must precede dry_run=False — never skip straight to real."""
        csv_path = write_valid_team_csv(tmp_path)
        call_order = []

        def mock_sync(teams_api, users_api, path, dry_run, default_joined_at=None):
            call_order.append(dry_run)
            return {"failed": 0}

        with patch("wizard.cmd_teams_sync_csv", side_effect=mock_sync), \
             patch("builtins.input", side_effect=[csv_path, "", "yes"]):
            _do_bulk_team_upload(teams_api=MagicMock(), users_api=MagicMock())

        assert call_order == [True, False], (
            f"Expected [True, False] but got {call_order}. "
            "dry_run=True must always run before dry_run=False."
        )

    def test_real_upload_not_called_on_cancel(self, tmp_path):
        """COMPLIANCE: cancelling must make zero real API calls."""
        csv_path = write_valid_team_csv(tmp_path)
        real_calls = []

        def mock_sync(teams_api, users_api, path, dry_run, default_joined_at=None):
            if not dry_run:
                real_calls.append("REAL CALL MADE")

        with patch("wizard.cmd_teams_sync_csv", side_effect=mock_sync), \
             patch("builtins.input", side_effect=[csv_path, "", "no"]):
            _do_bulk_team_upload(teams_api=MagicMock(), users_api=MagicMock())

        assert real_calls == [], "Real upload must not run when user cancels"

    def test_invalid_csv_blocks_dry_run_and_real_call(self, tmp_path):
        """COMPLIANCE: bad CSV must block ALL API calls — not just the real one."""
        csv_path = write_invalid_csv(tmp_path)

        with patch("wizard.cmd_teams_sync_csv") as mock_sync, \
             patch("builtins.input", return_value=csv_path):
            _do_bulk_team_upload(teams_api=MagicMock(), users_api=MagicMock())

        mock_sync.assert_not_called()

    def test_missing_file_blocks_all_api_calls(self, tmp_path):
        """Ease of use: missing file gives an error message, no API calls."""
        ghost = str(tmp_path / "nonexistent.csv")

        with patch("wizard.cmd_teams_sync_csv") as mock_sync, \
             patch("builtins.input", side_effect=[ghost, ""]):
            _do_bulk_team_upload(teams_api=MagicMock(), users_api=MagicMock())

        mock_sync.assert_not_called()

    def test_empty_path_returns_gracefully(self, tmp_path):
        """Ease of use: pressing Enter on empty path must not crash."""
        with patch("wizard.cmd_teams_sync_csv") as mock_sync, \
             patch("builtins.input", return_value=""):
            _do_bulk_team_upload(teams_api=MagicMock(), users_api=MagicMock())

        mock_sync.assert_not_called()

    @pytest.mark.parametrize("answer", ["no", "n", "cancel", "y", "Yes", "YES", " yes", "yes ", ""])
    def test_only_exact_lowercase_yes_triggers_upload(self, tmp_path, answer):
        """COMPLIANCE: only 'yes' (exact, lowercase) must trigger the real run."""
        csv_path = write_valid_team_csv(tmp_path)
        real_calls = []

        def mock_sync(teams_api, users_api, path, dry_run, default_joined_at=None):
            if not dry_run:
                real_calls.append(answer)

        with patch("wizard.cmd_teams_sync_csv", side_effect=mock_sync), \
             patch("builtins.input", side_effect=[csv_path, "", answer]):
            _do_bulk_team_upload(teams_api=MagicMock(), users_api=MagicMock())

        assert real_calls == [], f"Answer '{answer!r}' should NOT trigger real upload"

    def test_csv_validation_runs_before_dry_run(self, tmp_path):
        """COMPLIANCE: validation step must precede dry-run — bad CSV stops the whole flow."""
        # Write a CSV with valid structure but bad content
        path = tmp_path / "bad_content.csv"
        path.write_text("name,email,team\nAlice,not-an-email,BE\n")  # bad email + short team

        with patch("wizard.cmd_teams_sync_csv") as mock_sync, \
             patch("builtins.input", side_effect=[str(path), "yes"]):
            _do_bulk_team_upload(teams_api=MagicMock(), users_api=MagicMock())

        mock_sync.assert_not_called()

    def test_missing_file_error_printed_to_stdout(self, tmp_path, capsys):
        """Ease of use: clear error message when file is not found."""
        ghost = str(tmp_path / "missing.csv")
        with patch("builtins.input", side_effect=[ghost, ""]):
            _do_bulk_team_upload(teams_api=MagicMock(), users_api=MagicMock())
        assert "not found" in capsys.readouterr().out.lower()


# ── Bulk user delete ───────────────────────────────────────────────────────────

class TestBulkUserDeleteCompliance:

    def test_dry_run_called_before_real_delete(self, tmp_path):
        """COMPLIANCE: dry_run=True must precede dry_run=False — never delete without preview."""
        csv_path = write_valid_user_csv(tmp_path)
        call_order = []

        def mock_delete(users_api, path, dry_run):
            call_order.append(dry_run)
            return {"failed": 0}

        with patch("wizard.cmd_users_delete_by_csv", side_effect=mock_delete), \
             patch("builtins.input", side_effect=[csv_path, "yes"]):
            _do_bulk_user_delete(users_api=MagicMock())

        assert call_order == [True, False], (
            f"Expected [True, False] but got {call_order}. "
            "dry_run=True must always precede dry_run=False."
        )

    def test_real_delete_not_called_on_cancel(self, tmp_path):
        csv_path = write_valid_user_csv(tmp_path)
        real_calls = []

        def mock_delete(users_api, path, dry_run):
            if not dry_run:
                real_calls.append("DELETED")

        with patch("wizard.cmd_users_delete_by_csv", side_effect=mock_delete), \
             patch("builtins.input", side_effect=[csv_path, "no"]):
            _do_bulk_user_delete(users_api=MagicMock())

        assert real_calls == []

    def test_invalid_csv_blocks_dry_run_and_real_delete(self, tmp_path):
        csv_path = write_invalid_csv(tmp_path)

        with patch("wizard.cmd_users_delete_by_csv") as mock_delete, \
             patch("builtins.input", return_value=csv_path):
            _do_bulk_user_delete(users_api=MagicMock())

        mock_delete.assert_not_called()

    def test_missing_file_blocks_all_api_calls(self, tmp_path):
        ghost = str(tmp_path / "ghost.csv")

        with patch("wizard.cmd_users_delete_by_csv") as mock_delete, \
             patch("builtins.input", side_effect=[ghost, ""]):
            _do_bulk_user_delete(users_api=MagicMock())

        mock_delete.assert_not_called()

    def test_empty_path_returns_gracefully(self):
        with patch("wizard.cmd_users_delete_by_csv") as mock_delete, \
             patch("builtins.input", return_value=""):
            _do_bulk_user_delete(users_api=MagicMock())

        mock_delete.assert_not_called()

    @pytest.mark.parametrize("answer", ["no", "n", "cancel", "y", "Yes", "YES", " yes", "yes ", ""])
    def test_only_exact_lowercase_yes_triggers_delete(self, tmp_path, answer):
        csv_path = write_valid_user_csv(tmp_path)
        real_calls = []

        def mock_delete(users_api, path, dry_run):
            if not dry_run:
                real_calls.append(answer)
            return {"failed": 0}

        with patch("wizard.cmd_users_delete_by_csv", side_effect=mock_delete), \
             patch("builtins.input", side_effect=[csv_path, answer]):
            _do_bulk_user_delete(users_api=MagicMock())

        assert real_calls == [], f"Answer '{answer!r}' should NOT trigger real deletion"


# ── Health check ───────────────────────────────────────────────────────────────

class TestHealthCheck:

    def test_health_check_calls_list_not_destructive_methods(self):
        """COMPLIANCE: health check must be read-only — never mutate data."""
        mock_teams_api = MagicMock()
        mock_teams_api.list.return_value = iter([{"id": 1, "name": "Backend"}])

        _do_health_check(teams_api=mock_teams_api)

        mock_teams_api.list.assert_called_once()
        mock_teams_api.create.assert_not_called()
        mock_teams_api.delete.assert_not_called()
        mock_teams_api.update.assert_not_called()
        mock_teams_api.add_members.assert_not_called()
        mock_teams_api.remove_member.assert_not_called()

    def test_health_check_prints_success_on_connection(self, capsys):
        mock_teams_api = MagicMock()
        mock_teams_api.list.return_value = iter([{"id": 1, "name": "Backend"}])

        _do_health_check(teams_api=mock_teams_api)

        out = capsys.readouterr().out
        assert "successful" in out.lower() or "✓" in out

    def test_health_check_shows_team_count(self, capsys):
        mock_teams_api = MagicMock()
        mock_teams_api.list.return_value = iter([
            {"id": 1, "name": "Backend"},
            {"id": 2, "name": "Frontend"},
        ])

        _do_health_check(teams_api=mock_teams_api)

        out = capsys.readouterr().out
        assert "2" in out

    def test_health_check_handles_api_error_gracefully(self, capsys):
        """Ease of use: API errors print a clear message, no crash."""
        mock_teams_api = MagicMock()
        mock_teams_api.list.side_effect = Exception("Connection refused")

        # Should not raise
        _do_health_check(teams_api=mock_teams_api)

        out = capsys.readouterr().out
        assert "failed" in out.lower() or "✗" in out

    def test_health_check_on_empty_org(self, capsys):
        """Edge case: org with no teams should not error."""
        mock_teams_api = MagicMock()
        mock_teams_api.list.return_value = iter([])

        _do_health_check(teams_api=mock_teams_api)

        out = capsys.readouterr().out
        assert "0" in out or "no teams" in out.lower() or "successful" in out.lower()
