"""
`teams export`: teams + hierarchy + members → a CSV that `sync-hierarchy` loads
into another org. Pure row building, the round trip through the parser, the
read-only command, the CLI and wizard entry.
"""
import csv
import logging
import sys
from unittest.mock import MagicMock

import pytest

import linearb_ops
from linearb_ops import _parse_hierarchical_csv, build_team_export_rows, cmd_teams_export

TEAMS = [
    {"id": 100, "name": "All Teams", "parent_id": None},
    {"id": 1, "name": "Acme", "parent_id": 100},
    {"id": 2, "name": "Engineering", "parent_id": 1},
    {"id": 3, "name": "Backend", "parent_id": 2},
    {"id": 4, "name": "Empty Squad", "parent_id": 2},
    {"id": 5, "name": "Sales", "parent_id": 100},
]
USERS = [
    {"id": 11, "name": "Ann", "email": "ann@x.com"},
    {"id": 12, "name": "Bob", "email": None,                       # email on a merged identity
     "connected_users": {"platform_users": [{"email": "Bob@X.com", "is_primary": True}]}},
    {"id": 13, "name": "gh-bot", "email": None},                   # git account, no email
]
MEMBERS = {
    100: [{"id": 11, "joined_at": "2024-01-01T00:00:00"}],          # on the container
    1: [],
    2: [{"id": 11, "joined_at": "2024-02-01T00:00:00"}],
    3: [{"id": 11, "joined_at": "2024-03-01T00:00:00"},
        {"id": 12, "joined_at": "2024-03-05"},
        {"id": 13, "joined_at": "2024-03-06"},
        {"id": 11, "joined_at": "2024-03-07", "deleted_at": "2024-06-01"}],
    4: [],
    5: [{"id": 12, "joined_at": None}],
}


def _rows():
    return build_team_export_rows(TEAMS, MEMBERS, USERS)


class TestRows:

    def test_header_has_one_group_column_per_level(self):
        header, _, _ = _rows()
        assert header == ["name", "email", "joined_at", "group1", "group2", "group3"]

    def test_container_left_out_of_paths(self):
        _, rows, stats = _rows()
        assert all(r.get("group1") != "All Teams" for r in rows)
        assert stats["container_members"] == 1

    def test_member_row_has_full_path_and_date(self):
        _, rows, _ = _rows()
        ann = [r for r in rows if r["email"] == "ann@x.com" and r.get("group3") == "Backend"]
        assert ann == [{"name": "Ann", "email": "ann@x.com", "joined_at": "2024-03-01",
                        "group1": "Acme", "group2": "Engineering", "group3": "Backend"}]

    def test_email_from_merged_identity(self):
        _, rows, _ = _rows()
        assert {"bob@x.com"} == {r["email"] for r in rows if r["name"] == "Bob"}

    def test_empty_teams_get_a_team_only_row(self):
        _, rows, _ = _rows()
        assert {"name": "", "email": "", "joined_at": "",
                "group1": "Acme", "group2": "Engineering", "group3": "Empty Squad"} in rows
        assert {"name": "", "email": "", "joined_at": "", "group1": "Acme"} in rows

    def test_no_email_and_deleted_are_skipped_and_counted(self):
        _, rows, stats = _rows()
        assert stats["no_email"] == 1 and stats["deleted"] == 1
        assert stats["teams"] == 5 and stats["memberships"] == 4
        assert not any(r["name"] == "gh-bot" for r in rows)

    def test_parents_come_before_children(self):
        _, rows, _ = _rows()
        order = [r.get("group3") or r.get("group2") or r["group1"] for r in rows]
        assert order.index("Acme") < order.index("Engineering") < order.index("Backend")

    def test_single_root_not_named_all_teams_is_kept(self):
        """A lone root with another name may be a real team: keep it and its members."""
        teams = [{"id": 1, "name": "Acme", "parent_id": None},
                 {"id": 2, "name": "Eng", "parent_id": 1}]
        members = {1: [{"id": 11}], 2: []}
        _, rows, stats = build_team_export_rows(teams, members, USERS)
        assert {"name": "Ann", "email": "ann@x.com", "joined_at": "", "group1": "Acme"} in rows
        assert {"name": "", "email": "", "joined_at": "", "group1": "Acme", "group2": "Eng"} in rows
        assert stats["unclear_root"] == "Acme" and stats["container_members"] == 0

    def test_container_name_is_case_insensitive(self):
        teams = [{"id": 100, "name": "ALL TEAMS", "parent_id": None},
                 {"id": 1, "name": "Eng", "parent_id": 100}]
        _, rows, stats = build_team_export_rows(teams, {}, [])
        assert rows == [{"name": "", "email": "", "joined_at": "", "group1": "Eng"}]
        assert stats["unclear_root"] is None

    def test_email_shared_by_two_users_is_skipped(self):
        """Two LinearB users under one address would merge into one person on import."""
        users = [{"id": 11, "name": "Ann", "email": "ann@x.com"},
                 {"id": 14, "name": "Ann Two", "email": None,
                  "connected_users": {"platform_users": [{"email": "ANN@x.com"}]}},
                 {"id": 15, "name": "Cy", "email": "cy@x.com"}]
        members = {1: [{"id": 11}, {"id": 15}], 2: [{"id": 14}, {"id": 11}]}
        teams = [{"id": 100, "name": "All Teams", "parent_id": None},
                 {"id": 1, "name": "Eng", "parent_id": 100},
                 {"id": 2, "name": "Ops", "parent_id": 100}]
        _, rows, stats = build_team_export_rows(teams, members, users)
        assert [r["email"] for r in rows if r["email"]] == ["cy@x.com"]
        assert stats["duplicate_email"] == 3
        assert stats["duplicate_email_users"] == [11, 14]
        assert {"name": "", "email": "", "joined_at": "", "group1": "Ops"} in rows

    def test_same_user_on_several_teams_is_not_a_duplicate(self):
        _, _, stats = _rows()
        assert stats["duplicate_email"] == 0

    def test_several_roots_are_all_exported(self):
        teams = [{"id": 1, "name": "R&D", "parent_id": None},
                 {"id": 2, "name": "Sales", "parent_id": None}]
        _, rows, _ = build_team_export_rows(teams, {}, [])
        assert [r["group1"] for r in rows] == ["R&D", "Sales"]


class TestRoundTrip:

    def test_parser_rebuilds_hierarchy_and_memberships(self, tmp_path):
        header, rows, _ = _rows()
        p = tmp_path / "export.csv"
        with open(p, "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=header, restval="")
            w.writeheader()
            w.writerows(rows)

        levels, users = _parse_hierarchical_csv(str(p))
        flat = {k: v for level in levels for k, v in level.items()}
        assert flat == {"Acme": None, "Engineering": "Acme", "Sales": None,
                        "Backend": "Engineering", "Empty Squad": "Engineering"}
        by_email = {u["email"]: u for u in users}
        assert by_email["ann@x.com"]["teams"] == ["Engineering", "Backend"]
        assert by_email["ann@x.com"]["joined_at"]["Backend"] == "2024-03-01"
        assert by_email["bob@x.com"]["teams"] == ["Backend", "Sales"]
        assert "" not in by_email


class TestCommand:

    def _apis(self):
        teams_api, users_api = MagicMock(), MagicMock()
        teams_api.list.side_effect = lambda *a, **k: iter([dict(t) for t in TEAMS])
        teams_api.get_members.side_effect = lambda tid: MEMBERS.get(tid, [])
        users_api.list.return_value = iter(USERS)
        return teams_api, users_api

    def test_writes_csv_and_is_read_only(self, tmp_path):
        teams_api, users_api = self._apis()
        out = tmp_path / "o.csv"
        stats = cmd_teams_export(teams_api, users_api, str(out))
        assert stats["memberships"] == 4
        lines = out.read_text().splitlines()
        assert lines[0] == "name,email,joined_at,group1,group2,group3"
        for write in ("create", "create_and_wait", "update", "delete", "add_members",
                      "set_members", "remove_member"):
            getattr(teams_api, write).assert_not_called()

    def test_progress_logged_for_large_orgs(self, tmp_path, caplog):
        teams = [{"id": i, "name": f"T{i}", "parent_id": None} for i in range(1, 61)]
        teams_api, users_api = MagicMock(), MagicMock()
        teams_api.list.return_value = iter(teams)
        teams_api.get_members.return_value = []
        users_api.list.return_value = iter([])
        with caplog.at_level(logging.INFO):
            cmd_teams_export(teams_api, users_api, str(tmp_path / "o.csv"))
        assert "25/60 teams" in caplog.text and "50/60 teams" in caplog.text
        assert "60/60" not in caplog.text
        assert teams_api.get_members.call_count == 60

    def test_dry_run_leaves_file_untouched(self, tmp_path, caplog):
        teams_api, users_api = self._apis()
        out = tmp_path / "o.csv"
        out.write_text("keep me\n")
        with caplog.at_level(logging.INFO):
            stats = cmd_teams_export(teams_api, users_api, str(out), dry_run=True)
        assert stats["memberships"] == 4
        assert out.read_text() == "keep me\n"
        assert "[DRY RUN] Would write" in caplog.text

    def test_dry_run_does_not_create_file(self, tmp_path):
        teams_api, users_api = self._apis()
        out = tmp_path / "new.csv"
        cmd_teams_export(teams_api, users_api, str(out), dry_run=True)
        assert not out.exists()

    def test_no_teams_replaces_stale_file_and_reports(self, tmp_path, caplog):
        """An empty export must not leave an older export at the path looking current."""
        teams_api, users_api = MagicMock(), MagicMock()
        teams_api.list.return_value = iter([])
        out = tmp_path / "o.csv"
        out.write_text("name,email,joined_at,group1\nOld,old@x.com,,Stale\n")
        with caplog.at_level(logging.ERROR):
            assert cmd_teams_export(teams_api, users_api, str(out))["teams"] == 0
        assert out.read_text().splitlines() == ["name,email,joined_at"]
        assert "No teams to export" in caplog.text

    def test_container_only_org_exports_nothing(self, tmp_path):
        """'All Teams' with no child teams is still the container, not a team."""
        teams_api, users_api = MagicMock(), MagicMock()
        teams_api.list.return_value = iter([{"id": 100, "name": "All Teams", "parent_id": None}])
        teams_api.get_members.return_value = [{"id": 11}]
        users_api.list.return_value = iter(USERS)
        out = tmp_path / "o.csv"
        stats = cmd_teams_export(teams_api, users_api, str(out))
        assert stats["teams"] == 0 and stats["container_members"] == 1
        assert "All Teams" not in out.read_text()

    def test_cli_empty_export_exits_1(self, monkeypatch):
        monkeypatch.setattr(sys, "argv", ["linearb_ops.py", "teams", "export", "--csv", "o.csv"])
        monkeypatch.setattr(linearb_ops, "load_config", lambda *_: {})
        monkeypatch.setattr(linearb_ops, "resolve_secrets", lambda cfg, mode: {"linearb_api_key": "k"})
        monkeypatch.setattr(linearb_ops, "cmd_teams_export", MagicMock(return_value={"teams": 0}))
        with pytest.raises(SystemExit) as e:
            linearb_ops.main()
        assert e.value.code == 1

    def test_cli_dispatch(self, monkeypatch):
        monkeypatch.setattr(sys, "argv", ["linearb_ops.py", "teams", "export", "--csv", "o.csv"])
        monkeypatch.setattr(linearb_ops, "load_config", lambda *_: {})
        monkeypatch.setattr(linearb_ops, "resolve_secrets", lambda cfg, mode: {"linearb_api_key": "k"})
        called = MagicMock(return_value={"teams": 3})
        monkeypatch.setattr(linearb_ops, "cmd_teams_export", called)
        linearb_ops.main()
        assert called.call_args[0][2] == "o.csv"
        assert called.call_args.kwargs["dry_run"] is False

    def test_cli_dry_run_passed_through(self, monkeypatch):
        monkeypatch.setattr(sys, "argv", ["linearb_ops.py", "--dry-run", "teams", "export", "--csv", "o.csv"])
        monkeypatch.setattr(linearb_ops, "load_config", lambda *_: {})
        monkeypatch.setattr(linearb_ops, "resolve_secrets", lambda cfg, mode: {"linearb_api_key": "k"})
        called = MagicMock(return_value={"teams": 3})
        monkeypatch.setattr(linearb_ops, "cmd_teams_export", called)
        linearb_ops.main()
        assert called.call_args.kwargs["dry_run"] is True


class TestWizard:

    def test_existing_file_not_overwritten_without_y(self, tmp_path, monkeypatch):
        import wizard
        out = tmp_path / "o.csv"
        out.write_text("keep")
        answers = iter([str(out), ""])
        monkeypatch.setattr("builtins.input", lambda *_: next(answers))
        called = MagicMock()
        monkeypatch.setattr(wizard, "cmd_teams_export", called)
        wizard._do_export_teams(teams_api=MagicMock(), users_api=MagicMock())
        called.assert_not_called()
        assert out.read_text() == "keep"
