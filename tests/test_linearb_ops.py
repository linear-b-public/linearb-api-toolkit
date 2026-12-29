"""
tests/test_linearb_ops.py
━━━━━━━━━━━━━━━━━━━━━━━━━
Pillar: Compliance + Ease of Use
Tests for linearb_ops.py command handlers.

Key invariants:
  - Empty CSV never causes an IndexError (previously a known bug — must stay fixed).
  - read_csv handles Windows BOM encoding transparently.
  - dry_run=True never makes delete/create/patch API calls.
  - Teams not found in LinearB are skipped with a warning, not a crash.
  - Users not found in LinearB are skipped with a warning, not a crash.
  - Combined delete processes users before teams.
"""

import csv
import pytest
from unittest.mock import MagicMock, patch, call
from linearb_ops import (
    read_csv,
    cmd_teams_delete_by_csv,
    cmd_users_delete_by_csv,
    cmd_delete_combined,
    cmd_teams_list,
)


# ── Helpers ────────────────────────────────────────────────────────────────────

def write_csv(path, rows, fieldnames=None, encoding="utf-8"):
    if fieldnames is None and rows:
        fieldnames = list(rows[0].keys())
    with open(path, "w", newline="", encoding=encoding) as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames or [])
        writer.writeheader()
        writer.writerows(rows)
    return str(path)


# ── read_csv ───────────────────────────────────────────────────────────────────

class TestReadCsv:

    def test_reads_standard_utf8_csv(self, tmp_path):
        path = write_csv(tmp_path / "test.csv", [
            {"name": "Alice", "email": "alice@example.com"},
        ])
        rows = read_csv(path)
        assert len(rows) == 1
        assert rows[0]["email"] == "alice@example.com"

    def test_handles_windows_bom_encoding(self, tmp_path):
        """BOM (byte order mark) from Windows Excel must be stripped from column names."""
        path = write_csv(tmp_path / "bom.csv", [
            {"name": "Alice", "email": "alice@example.com"},
        ], encoding="utf-8-sig")
        rows = read_csv(path)
        assert len(rows) == 1
        assert "name" in rows[0], "BOM should not appear in column name"
        assert "﻿name" not in rows[0]

    def test_skips_fully_empty_rows(self, tmp_path):
        path = tmp_path / "test.csv"
        path.write_text("name,email\nAlice,alice@example.com\n,,\n\n")
        rows = read_csv(str(path))
        assert len(rows) == 1

    def test_returns_list_of_dicts(self, tmp_path):
        path = write_csv(tmp_path / "test.csv", [
            {"a": "1", "b": "2"},
            {"a": "3", "b": "4"},
        ])
        rows = read_csv(path)
        assert all(isinstance(r, dict) for r in rows)
        assert len(rows) == 2


# ── cmd_teams_delete_by_csv ────────────────────────────────────────────────────

class TestCmdTeamsDeleteByCsv:

    def test_empty_csv_does_not_crash(self, tmp_path):
        """BUG FIX: rows[0] on empty CSV used to raise IndexError — must stay fixed."""
        path = write_csv(tmp_path / "empty.csv", [], fieldnames=["name"])
        mock_api = MagicMock()
        # Must not raise
        cmd_teams_delete_by_csv(mock_api, path, dry_run=True)
        mock_api.find_by_name.assert_not_called()

    def test_dry_run_makes_no_delete_calls(self, tmp_path):
        """COMPLIANCE: dry_run=True must never call delete."""
        path = write_csv(tmp_path / "teams.csv", [{"name": "Backend"}])
        mock_api = MagicMock()
        mock_api.find_by_name.return_value = {"id": 1, "name": "Backend"}
        cmd_teams_delete_by_csv(mock_api, path, dry_run=True)
        mock_api.delete.assert_not_called()

    def test_deletes_team_by_name_in_real_run(self, tmp_path):
        path = write_csv(tmp_path / "teams.csv", [{"name": "Backend"}])
        mock_api = MagicMock()
        mock_api.find_by_name.return_value = {"id": 42, "name": "Backend"}
        cmd_teams_delete_by_csv(mock_api, path, dry_run=False)
        mock_api.delete.assert_called_once_with(42)

    def test_unfound_team_skipped_no_crash(self, tmp_path):
        """Ease of use: teams not in LinearB are warned, not crashed on."""
        path = write_csv(tmp_path / "teams.csv", [{"name": "GhostTeam"}])
        mock_api = MagicMock()
        mock_api.find_by_name.return_value = None
        cmd_teams_delete_by_csv(mock_api, path, dry_run=False)
        mock_api.delete.assert_not_called()

    def test_uses_team_column_fallback(self, tmp_path):
        """CSV with 'team' column instead of 'name' should still work."""
        path = write_csv(tmp_path / "teams.csv", [{"team": "Backend"}], fieldnames=["team"])
        mock_api = MagicMock()
        mock_api.find_by_name.return_value = {"id": 5, "name": "Backend"}
        cmd_teams_delete_by_csv(mock_api, path, dry_run=False)
        mock_api.find_by_name.assert_called_once_with("Backend")

    def test_multiple_teams_all_processed(self, tmp_path):
        path = write_csv(tmp_path / "teams.csv", [
            {"name": "Backend"},
            {"name": "Frontend"},
        ])
        mock_api = MagicMock()
        mock_api.find_by_name.side_effect = lambda n: {"id": hash(n) % 100, "name": n}
        cmd_teams_delete_by_csv(mock_api, path, dry_run=False)
        assert mock_api.delete.call_count == 2


# ── cmd_users_delete_by_csv ────────────────────────────────────────────────────

class TestCmdUsersDeleteByCsv:

    def test_dry_run_makes_no_delete_calls(self, tmp_path):
        path = write_csv(tmp_path / "users.csv", [{"email": "alice@company.com"}])
        mock_api = MagicMock()
        mock_api.find_by_email.return_value = {"id": 1}
        cmd_users_delete_by_csv(mock_api, path, dry_run=True)
        mock_api.delete.assert_not_called()

    def test_deletes_user_by_email_in_real_run(self, tmp_path):
        path = write_csv(tmp_path / "users.csv", [{"email": "alice@company.com"}])
        mock_api = MagicMock()
        mock_api.find_by_email.return_value = {"id": 7}
        cmd_users_delete_by_csv(mock_api, path, dry_run=False)
        mock_api.delete.assert_called_once_with(7)

    def test_unfound_user_skipped_no_crash(self, tmp_path):
        path = write_csv(tmp_path / "users.csv", [{"email": "ghost@company.com"}])
        mock_api = MagicMock()
        mock_api.find_by_email.return_value = None
        cmd_users_delete_by_csv(mock_api, path, dry_run=False)
        mock_api.delete.assert_not_called()

    def test_multiple_users_all_processed(self, tmp_path):
        path = write_csv(tmp_path / "users.csv", [
            {"email": "alice@company.com"},
            {"email": "bob@company.com"},
        ])
        mock_api = MagicMock()
        mock_api.find_by_email.side_effect = lambda e: {"id": hash(e) % 100}
        cmd_users_delete_by_csv(mock_api, path, dry_run=False)
        assert mock_api.delete.call_count == 2


# ── cmd_delete_combined ────────────────────────────────────────────────────────

class TestCmdDeleteCombined:

    def test_empty_csv_does_not_crash(self, tmp_path):
        path = write_csv(tmp_path / "empty.csv", [], fieldnames=["email", "team"])
        mock_teams = MagicMock()
        mock_users = MagicMock()
        cmd_delete_combined(mock_teams, mock_users, path, dry_run=True)
        mock_users.find_by_email.assert_not_called()
        mock_teams.find_by_name.assert_not_called()

    def test_users_deleted_before_teams(self, tmp_path):
        """COMPLIANCE: users must be processed before teams to avoid membership conflicts."""
        path = write_csv(tmp_path / "combined.csv", [
            {"email": "alice@company.com", "team": "Backend"},
        ])
        call_order = []
        mock_teams = MagicMock()
        mock_users = MagicMock()

        mock_users.find_by_email.side_effect = lambda e: (
            call_order.append("user_lookup"), {"id": 1}
        )[1]
        mock_teams.find_by_name.side_effect = lambda n: (
            call_order.append("team_lookup"), {"id": 2}
        )[1]

        cmd_delete_combined(mock_teams, mock_users, path, dry_run=False)
        assert call_order.index("user_lookup") < call_order.index("team_lookup"), (
            "Users must be looked up and deleted before teams"
        )

    def test_email_only_csv_skips_team_deletion(self, tmp_path):
        path = write_csv(tmp_path / "users.csv", [{"email": "alice@company.com"}])
        mock_teams = MagicMock()
        mock_users = MagicMock()
        mock_users.find_by_email.return_value = {"id": 1}
        cmd_delete_combined(mock_teams, mock_users, path, dry_run=False)
        mock_teams.find_by_name.assert_not_called()

    def test_team_only_csv_skips_user_deletion(self, tmp_path):
        path = write_csv(tmp_path / "teams.csv", [{"team": "Backend"}], fieldnames=["team"])
        mock_teams = MagicMock()
        mock_users = MagicMock()
        mock_teams.find_by_name.return_value = {"id": 1, "name": "Backend"}
        cmd_delete_combined(mock_teams, mock_users, path, dry_run=False)
        mock_users.find_by_email.assert_not_called()

    def test_dry_run_makes_no_delete_calls(self, tmp_path):
        path = write_csv(tmp_path / "combined.csv", [
            {"email": "alice@company.com", "team": "Backend"},
        ])
        mock_teams = MagicMock()
        mock_users = MagicMock()
        mock_users.find_by_email.return_value = {"id": 1}
        mock_teams.find_by_name.return_value = {"id": 2, "name": "Backend"}
        cmd_delete_combined(mock_teams, mock_users, path, dry_run=True)
        mock_users.delete.assert_not_called()
        mock_teams.delete.assert_not_called()

    def test_deduplicates_team_names(self, tmp_path):
        """Same team appearing multiple times (from multiple user rows) deleted only once."""
        path = write_csv(tmp_path / "combined.csv", [
            {"email": "alice@company.com", "team": "Backend"},
            {"email": "bob@company.com",   "team": "Backend"},
        ])
        mock_teams = MagicMock()
        mock_users = MagicMock()
        mock_users.find_by_email.return_value = {"id": 1}
        mock_teams.find_by_name.return_value = {"id": 2, "name": "Backend"}
        cmd_delete_combined(mock_teams, mock_users, path, dry_run=False)
        assert mock_teams.delete.call_count == 1


# ── cmd_teams_list ─────────────────────────────────────────────────────────────

class TestCmdTeamsList:

    def test_prints_team_info(self, caplog):
        import logging
        mock_api = MagicMock()
        mock_api.list.return_value = iter([
            {"id": 1, "name": "Backend", "initials": "BE", "contributors": []},
        ])

        class Args:
            search = None

        with caplog.at_level(logging.INFO):
            users_api = MagicMock()
            users_api.list.return_value = [{"id": 9, "team_membership": [{"id": 1, "name": "Backend"}]},
                                           {"id": 8, "team_membership": [{"id": 1, "name": "Backend"}]}]
            cmd_teams_list(mock_api, Args(), users_api)
        assert "Backend" in caplog.text
        assert "members=2" in caplog.text      # the API's `contributors` is empty

    def test_prints_no_teams_message_when_empty(self, caplog):
        import logging
        mock_api = MagicMock()
        mock_api.list.return_value = iter([])

        class Args:
            search = None

        with caplog.at_level(logging.INFO):
            cmd_teams_list(mock_api, Args(), MagicMock())
        assert "no teams" in caplog.text.lower()


def test_hierarchical_csv_extra_emails(tmp_path):
    from linearb_ops import _parse_hierarchical_csv
    p = tmp_path / "t.csv"
    p.write_text(
        "name,email,team,group1,extra_emails\n"
        "Ann,ann@x.com,Dev,Eng,ann.ctr@x.com;ann2@x.com\n"
        "Bob,bob@x.com,Dev,Eng,\n"
    )
    _, users = _parse_hierarchical_csv(str(p))
    by = {u["email"]: u for u in users}
    assert by["ann@x.com"]["extra_emails"] == ["ann.ctr@x.com", "ann2@x.com"]
    assert by["bob@x.com"]["extra_emails"] == []


def test_hierarchical_sync_sends_extra_emails_on_create(tmp_path, monkeypatch):
    from unittest.mock import MagicMock
    import linearb_ops
    monkeypatch.setattr(linearb_ops.time, "sleep", lambda *_: None)
    p = tmp_path / "t.csv"
    p.write_text(
        "name,email,team,group1,extra_emails\n"
        "Ann,ann@x.com,Dev,Eng,ann.ctr@x.com\n"
        "Bob,bob@x.com,Dev,Eng,\n"
    )
    teams_api, users_api = MagicMock(), MagicMock()
    teams_api.list.return_value = []
    users_api.list.return_value = []
    try:
        linearb_ops.cmd_teams_sync_hierarchical_csv(teams_api, users_api, str(p), dry_run=False)
    except Exception:
        pass  # later steps (membership lookups) are mocked loosely; only the create call matters
    sent = users_api.create_and_wait.call_args[0][0]
    by = {u["email"]: u for u in sent}
    assert by["ann@x.com"]["custom_info"] == {"extra_emails": ["ann.ctr@x.com"]}
    assert "custom_info" not in by["bob@x.com"]


def test_hierarchical_csv_extra_emails_case_insensitive_dedup(tmp_path):
    from linearb_ops import _parse_hierarchical_csv
    p = tmp_path / "t.csv"
    p.write_text(
        "name,email,team,group1,extra_emails\n"
        "Ann,ann@x.com,Dev,Eng,Ann.Ctr@x.com\n"
        "Ann,ann@x.com,QA,Eng,ann.ctr@x.com;ANN@x.com\n"
    )
    _, users = _parse_hierarchical_csv(str(p))
    assert users[0]["extra_emails"] == ["Ann.Ctr@x.com"]


def test_hierarchical_csv_extra_emails_conflicts_skipped(tmp_path, caplog):
    from linearb_ops import _parse_hierarchical_csv
    p = tmp_path / "t.csv"
    p.write_text(
        "name,email,team,group1,extra_emails\n"
        "Ann,ann@x.com,Dev,Eng,shared@x.com;Bob@x.com\n"
        "Bob,bob@x.com,Dev,Eng,shared@x.com;bob.ctr@x.com\n"
    )
    _, users = _parse_hierarchical_csv(str(p))
    by = {u["email"]: u for u in users}
    assert by["ann@x.com"]["extra_emails"] == ["shared@x.com"]      # Bob's primary dropped
    assert by["bob@x.com"]["extra_emails"] == ["bob.ctr@x.com"]     # alias already claimed by Ann
    assert "another user's primary email" in caplog.text
    assert "already listed for ann@x.com" in caplog.text


def test_hierarchical_sync_warns_extra_emails_for_existing_user(tmp_path, monkeypatch, caplog):
    from unittest.mock import MagicMock
    import linearb_ops
    monkeypatch.setattr(linearb_ops.time, "sleep", lambda *_: None)
    p = tmp_path / "t.csv"
    p.write_text(
        "name,email,team,group1,extra_emails\n"
        "Ann,ann@x.com,Dev,Eng,ann.ctr@x.com\n"
    )
    teams_api, users_api = MagicMock(), MagicMock()
    teams_api.list.return_value = []
    users_api.list.return_value = [{"id": 1, "email": "ann@x.com", "team_membership": []}]
    try:
        linearb_ops.cmd_teams_sync_hierarchical_csv(teams_api, users_api, str(p), dry_run=True)
    except Exception:
        pass
    users_api.create_and_wait.assert_not_called()
    assert "ann@x.com already exists — extra_emails not applied" in caplog.text


# ── No-op sync: no settle sleep, no verification re-fetch ────────────────────

def _noop_apis():
    """Org where every CSV user and membership already exists."""
    teams_api, users_api = MagicMock(), MagicMock()
    teams_api.list.return_value = [{"id": 10, "name": "Dev", "parent_id": None},
                                   {"id": 11, "name": "Eng", "parent_id": None}]
    users_api.list.return_value = [
        {"id": 1, "name": "Ann", "email": "ann@x.com",
         "team_membership": [{"name": "Dev"}]},
    ]
    return teams_api, users_api


def test_flat_sync_noop_does_not_sleep(tmp_path, monkeypatch):
    import linearb_ops
    sleep = MagicMock()
    monkeypatch.setattr(linearb_ops.time, "sleep", sleep)
    p = tmp_path / "t.csv"
    p.write_text("name,email,team\nAnn,ann@x.com,Dev\n")
    teams_api, users_api = _noop_apis()
    linearb_ops.cmd_teams_sync_csv(teams_api, users_api, str(p), dry_run=False)
    sleep.assert_not_called()
    assert users_api.list.call_count == 1          # no verification re-fetch
    users_api.create_and_wait.assert_not_called()
    teams_api.add_members.assert_not_called()


def test_flat_sync_with_changes_still_verifies(tmp_path, monkeypatch):
    import linearb_ops
    sleep = MagicMock()
    monkeypatch.setattr(linearb_ops.time, "sleep", sleep)
    p = tmp_path / "t.csv"
    p.write_text("name,email,team\nAnn,ann@x.com,Dev\nAnn,ann@x.com,Eng\n")
    teams_api, users_api = _noop_apis()
    linearb_ops.cmd_teams_sync_csv(teams_api, users_api, str(p), dry_run=False)
    teams_api.add_members.assert_called_once()
    sleep.assert_called_once_with(10)               # verify path unchanged
    assert users_api.list.call_count == 2


def test_hierarchical_sync_noop_does_not_sleep(tmp_path, monkeypatch):
    import linearb_ops
    sleep = MagicMock()
    monkeypatch.setattr(linearb_ops.time, "sleep", sleep)
    p = tmp_path / "t.csv"
    p.write_text("name,email,team\nAnn,ann@x.com,Dev\n")
    teams_api, users_api = _noop_apis()
    linearb_ops.cmd_teams_sync_hierarchical_csv(teams_api, users_api, str(p), dry_run=False)
    sleep.assert_not_called()
    users_api.create_and_wait.assert_not_called()


# ── PII: bulk sync output never contains user data returned by the API ──────

_EMAIL_RE = r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"


def _org_with_other_people():
    """LinearB org containing people NOT in the CSV, incl. no-email GitHub accounts whose
    raw records carry other identities' emails (shape seen in real orgs)."""
    teams_api, users_api = MagicMock(), MagicMock()
    teams_api.list.return_value = [{"id": 10, "name": "Dev", "parent_id": None}]
    users_api.list.return_value = [
        {"id": 1, "name": "Ann", "email": "ann@x.com", "team_membership": []},
        {"id": 2, "name": "Other", "email": "not.in.csv@corp.com", "team_membership": []},
    ] + [
        {"id": 100 + i, "name": f"gh-user-{i}", "email": None, "team_membership": [],
         "connected_users": {"contributors": [{"email": f"hidden{i}@corp.com"}]}}
        for i in range(7)
    ] + [
        # No email on any identity at all — the only kind still skipped
        {"id": 200 + i, "name": f"gh-user-x{i}", "email": None, "team_membership": [],
         "connected_users": {"contributors": [{"email": None}]}}
        for i in range(7)
    ]
    return teams_api, users_api


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize("fn_name", ["cmd_teams_sync_csv", "cmd_teams_sync_hierarchical_csv"])
def test_bulk_sync_logs_no_emails_from_api(tmp_path, monkeypatch, caplog, capsys, fn_name, dry_run):
    import logging, re
    import linearb_ops
    monkeypatch.setattr(linearb_ops.time, "sleep", lambda *_: None)
    p = tmp_path / "t.csv"
    p.write_text("name,email,team\nAnn,ann@x.com,Dev\n")
    teams_api, users_api = _org_with_other_people()
    caplog.set_level(logging.DEBUG)          # every level, every logger
    getattr(linearb_ops, fn_name)(teams_api, users_api, str(p), dry_run=dry_run)

    output = caplog.text + capsys.readouterr().out
    api_emails = {"not.in.csv@corp.com"} | {f"hidden{i}@corp.com" for i in range(7)}
    leaked = api_emails & set(re.findall(_EMAIL_RE, output))
    assert not leaked, f"emails from API responses leaked into output: {leaked}"
    assert "gh-user-" not in output            # no names from API records either
    # Users whose only email is on a merged identity are matchable now; only
    # users with no email on any identity are skipped.
    assert "7 user(s) with no email skipped — ids: 200, 201, 202, 203, 204 (+2 more)" in caplog.text
