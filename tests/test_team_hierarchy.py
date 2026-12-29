"""
Hierarchical team sync features:
custom hierarchy columns, parent-conflict warnings, consecutive-duplicate
collapsing, depth ordering, '(Direct)' sub-teams, --in-place, move to top
level, `teams list --tree`, and the `teams sync-hierarchy` CLI.
"""

import logging
import sys
from unittest.mock import MagicMock

import pytest

import linearb_ops
from linearb_ops import (
    _parse_hierarchical_csv,
    cmd_teams_list,
    cmd_teams_sync_hierarchical_csv,
    format_team_tree,
    team_member_counts,
)


def _csv(tmp_path, text):
    p = tmp_path / "h.csv"
    p.write_text(text)
    return str(p)


def _flat(levels):
    """{team: parent} across all levels."""
    return {k: v for level in levels for k, v in level.items()}


# ── Parsing ──────────────────────────────────────────────────────────────────

class TestLevelCols:

    def test_custom_columns_case_insensitive(self, tmp_path):
        p = _csv(tmp_path,
                 "name,email,Org,Department,Team\n"
                 "Ann,ann@x.com,Acme,Engineering,Platform\n"
                 "Bob,bob@x.com,Acme,Product,\n")
        levels, users = _parse_hierarchical_csv(p, level_cols=["org", "department", "team"])
        assert levels == [{"Acme": None},
                          {"Engineering": "Acme", "Product": "Acme"},
                          {"Platform": "Engineering"}]
        by = {u["email"]: u["teams"] for u in users}
        assert by == {"ann@x.com": ["Platform"], "bob@x.com": ["Product"]}

    def test_custom_columns_ignore_group_columns(self, tmp_path):
        p = _csv(tmp_path,
                 "name,email,group1,dept\n"
                 "Ann,ann@x.com,Ignored,Eng\n")
        levels, _ = _parse_hierarchical_csv(p, level_cols=["dept"])
        assert _flat(levels) == {"Eng": None}

    def test_missing_column_raises(self, tmp_path):
        p = _csv(tmp_path, "name,email,team\nAnn,ann@x.com,Dev\n")
        with pytest.raises(linearb_ops.HierarchyInputError, match="department"):
            _parse_hierarchical_csv(p, level_cols=["department", "team"])

    def test_default_detection_unchanged(self, tmp_path):
        p = _csv(tmp_path,
                 "name,email,team,GROUP2,group1\n"
                 "Ann,ann@x.com,Dev,Eng,Co\n")
        levels, _ = _parse_hierarchical_csv(p)
        assert levels == [{"Co": None}, {"Eng": "Co"}, {"Dev": "Eng"}]


class TestNameRules:

    def test_consecutive_duplicate_is_one_level(self, tmp_path):
        """Before: 'X Team' at two columns became its own parent."""
        p = _csv(tmp_path,
                 "name,email,group1,group2,team\n"
                 "Ann,ann@x.com,Co,X Team,X Team\n")
        levels, users = _parse_hierarchical_csv(p)
        flat = _flat(levels)
        assert flat == {"Co": None, "X Team": "Co"}
        assert users[0]["teams"] == ["X Team"]

    def test_consecutive_duplicate_case_insensitive(self, tmp_path):
        p = _csv(tmp_path, "name,email,group1,team\nAnn,ann@x.com,Core,CORE\n")
        levels, _ = _parse_hierarchical_csv(p)
        assert _flat(levels) == {"Core": None}

    def test_name_under_two_parents_warns_and_keeps_first(self, tmp_path, caplog):
        p = _csv(tmp_path,
                 "name,email,group1,team\n"
                 "Ann,ann@x.com,Eng,Platform\n"
                 "Bob,bob@x.com,Product,platform\n")
        with caplog.at_level(logging.WARNING):
            levels, users = _parse_hierarchical_csv(p)
        assert _flat(levels)["Platform"] == "Eng"
        assert "'Platform' appears under several parents" in caplog.text
        assert "keeping 'Eng'" in caplog.text
        # Bob is still assigned, to the one canonical team
        assert {u["email"]: u["teams"] for u in users}["bob@x.com"] == ["Platform"]

    def test_same_name_at_different_columns_is_one_team(self, tmp_path):
        p = _csv(tmp_path,
                 "name,email,group1,group2,team\n"
                 "Ann,ann@x.com,Co,Eng,Platform\n"
                 "Bob,bob@x.com,Co,,Eng\n")
        levels, _ = _parse_hierarchical_csv(p)
        names = [n for level in levels for n in level]
        assert names.count("Eng") == 1

    def test_levels_follow_tree_depth_not_column(self, tmp_path):
        """A parent is always on an earlier level than its child, even when the
        parent was first seen in a deeper column than the child's column."""
        p = _csv(tmp_path,
                 "name,email,group1,group2,group3\n"
                 "Ann,ann@x.com,P,Q,R\n"
                 "Bob,bob@x.com,R,S,\n")
        levels, _ = _parse_hierarchical_csv(p)
        depth = {n: i for i, level in enumerate(levels) for n in level}
        assert depth["R"] < depth["S"]
        assert levels[depth["S"]]["S"] == "R"


class TestHeaderCase:

    def test_capitalized_person_headers_are_read(self, tmp_path):
        """'Name,Email,Joined_At' must not turn every row into a team-only row."""
        p = _csv(tmp_path,
                 "Name,Email,Group1,Team,Joined_At\n"
                 "Ann,ann@x.com,Eng,Platform,2024-01-15\n")
        levels, users = _parse_hierarchical_csv(p)
        assert _flat(levels) == {"Eng": None, "Platform": "Eng"}
        assert len(users) == 1
        assert users[0]["email"] == "ann@x.com" and users[0]["name"] == "Ann"
        assert users[0]["teams"] == ["Platform"]
        assert users[0]["joined_at"] == {"Platform": "2024-01-15"}


class TestDirect:

    def test_members_of_parent_team_go_to_direct(self, tmp_path):
        p = _csv(tmp_path,
                 "name,email,group1,team,joined_at\n"
                 "Ann,ann@x.com,Eng,Platform,\n"
                 "Bob,bob@x.com,Eng,,2024-02-01\n")
        levels, users = _parse_hierarchical_csv(p, direct=True)
        flat = _flat(levels)
        assert flat["Eng (Direct)"] == "Eng"
        by = {u["email"]: u for u in users}
        assert by["bob@x.com"]["teams"] == ["Eng (Direct)"]
        assert by["bob@x.com"]["joined_at"] == {"Eng (Direct)": "2024-02-01"}
        assert by["ann@x.com"]["teams"] == ["Platform"]

    def test_leaf_members_untouched(self, tmp_path):
        p = _csv(tmp_path, "name,email,group1,team\nAnn,ann@x.com,Eng,Platform\n")
        levels, users = _parse_hierarchical_csv(p, direct=True)
        assert "Platform (Direct)" not in _flat(levels)
        assert "Eng (Direct)" not in _flat(levels)
        assert users[0]["teams"] == ["Platform"]

    def test_off_by_default(self, tmp_path):
        p = _csv(tmp_path,
                 "name,email,group1,team\n"
                 "Ann,ann@x.com,Eng,Platform\n"
                 "Bob,bob@x.com,Eng,\n")
        levels, users = _parse_hierarchical_csv(p)
        assert "Eng (Direct)" not in _flat(levels)
        assert {u["email"]: u["teams"] for u in users}["bob@x.com"] == ["Eng"]

    def test_direct_name_in_csv_under_other_parent_raises(self, tmp_path):
        """'Eng (Direct)' above Eng would make a cycle (Eng → Eng (Direct) → Eng)."""
        p = _csv(tmp_path,
                 "name,email,group1,group2,team\n"
                 "Ann,ann@x.com,Eng (Direct),Eng,Platform\n"
                 "Bob,bob@x.com,Eng (Direct),Eng,\n")
        with pytest.raises(linearb_ops.HierarchyInputError, match="Eng \\(Direct\\)"):
            _parse_hierarchical_csv(p, direct=True)

    def test_direct_name_in_csv_under_its_team_is_reused(self, tmp_path):
        """An export of an org synced with --direct already lists 'X (Direct)' under X."""
        p = _csv(tmp_path,
                 "name,email,group1,group2\n"
                 "Ann,ann@x.com,Eng,eng (direct)\n"
                 "Bob,bob@x.com,Eng,\n")
        levels, users = _parse_hierarchical_csv(p, direct=True)
        assert _flat(levels) == {"Eng": None, "eng (direct)": "Eng"}
        assert {u["email"]: u["teams"] for u in users}["bob@x.com"] == ["eng (direct)"]

    def test_direct_name_too_long_raises_before_users_change(self, tmp_path):
        long = "T" * 95                     # + " (Direct)" = 104 > 100
        p = _csv(tmp_path,
                 "name,email,group1,team\n"
                 f"Ann,ann@x.com,{long},Platform\n"
                 f"Bob,bob@x.com,{long},\n")
        with pytest.raises(linearb_ops.HierarchyInputError, match="longer than 100"):
            _parse_hierarchical_csv(p, direct=True)

    def test_direct_name_taken_by_unrelated_linearb_team_raises(self, tmp_path):
        p = _csv(tmp_path,
                 "name,email,group1,team\n"
                 "Ann,ann@x.com,Eng,Platform\n"
                 "Bob,bob@x.com,Eng,\n")
        teams_api, users_api = _apis([
            {"id": 1, "name": "Eng", "parent_id": None},
            {"id": 2, "name": "Sales", "parent_id": None},
            {"id": 3, "name": "Eng (Direct)", "parent_id": 2},
        ])
        with pytest.raises(linearb_ops.HierarchyInputError, match="already exists in LinearB"):
            cmd_teams_sync_hierarchical_csv(teams_api, users_api, p, dry_run=False, direct=True)
        for write in ("create_and_wait", "update", "add_members"):
            getattr(teams_api, write).assert_not_called()
        users_api.create_and_wait.assert_not_called()

    def test_direct_listed_under_its_team_but_live_elsewhere_raises(self, tmp_path):
        """CSV puts 'Eng (Direct)' under Eng, but in LinearB it's under Sales: with
        --in-place it would stay there and get Eng's members."""
        p = _csv(tmp_path,
                 "name,email,group1,group2\n"
                 "Ann,ann@x.com,Eng,Eng (Direct)\n"
                 "Bob,bob@x.com,Eng,\n")
        teams_api, users_api = _apis([
            {"id": 1, "name": "Eng", "parent_id": None},
            {"id": 2, "name": "Sales", "parent_id": None},
            {"id": 3, "name": "Eng (Direct)", "parent_id": 2},
        ])
        with pytest.raises(linearb_ops.HierarchyInputError, match="already exists in LinearB"):
            cmd_teams_sync_hierarchical_csv(teams_api, users_api, p, dry_run=False,
                                            direct=True, in_place=True)
        for write in ("create_and_wait", "update", "add_members"):
            getattr(teams_api, write).assert_not_called()

    def test_nested_direct_team_is_created(self, tmp_path):
        """Eng and a CSV-listed 'Eng (Direct)' both have sub-teams and direct members."""
        p = _csv(tmp_path,
                 "name,email,group1,group2,group3\n"
                 "Ann,ann@x.com,Eng,Eng (Direct),Squad\n"
                 "Bob,bob@x.com,Eng,,\n"
                 "Cy,cy@x.com,Eng,Eng (Direct),\n")
        levels, users = _parse_hierarchical_csv(p, direct=True)
        flat = _flat(levels)
        assert flat["Eng (Direct) (Direct)"] == "Eng (Direct)"
        by = {u["email"]: u["teams"] for u in users}
        assert by == {"ann@x.com": ["Squad"],
                      "bob@x.com": ["Eng (Direct) (Direct)"],     # leaf, not the non-leaf Eng (Direct)
                      "cy@x.com": ["Eng (Direct) (Direct)"]}
        # every team a member lands on is in the hierarchy, so it gets created
        assert all(t in flat for ts in by.values() for t in ts)

    def test_linearb_only_direct_team_with_subteams_gets_its_own(self, tmp_path, caplog):
        p = _csv(tmp_path, "name,email,group1\nBob,bob@x.com,Eng\n")
        teams_api, users_api = _apis([
            {"id": 1, "name": "Eng", "parent_id": None},
            {"id": 2, "name": "Eng (Direct)", "parent_id": 1},
            {"id": 3, "name": "Squad", "parent_id": 2},
        ])
        users_api.list.return_value = [
            {"id": 12, "name": "Bob", "email": "bob@x.com", "team_membership": []}]
        with caplog.at_level(logging.INFO):
            cmd_teams_sync_hierarchical_csv(teams_api, users_api, p, dry_run=True, direct=True)
        assert "+ direct sub-team: 'Eng (Direct) (Direct)'" in caplog.text
        assert "bob@x.com → Eng (Direct) (Direct)" in caplog.text and "[new team]" in caplog.text

    def test_member_skipped_for_missing_team_counts_as_failure(self, tmp_path, caplog):
        p = _csv(tmp_path, "name,email,group1,team\nAnn,ann@x.com,Eng,New\n")
        teams_api, users_api = _apis([{"id": 1, "name": "Eng", "parent_id": None}])
        teams_api.create_and_wait.return_value = {}        # job "succeeds" but team never appears
        users_api.list.return_value = [
            {"id": 11, "name": "Ann", "email": "ann@x.com", "team_membership": []}]
        with caplog.at_level(logging.INFO):
            summary = cmd_teams_sync_hierarchical_csv(teams_api, users_api, p, dry_run=False)
        assert summary == {"failed": 1}
        assert "'New' not found — ann@x.com not added" in caplog.text
        assert "Hierarchical sync complete" not in caplog.text

    def test_existing_linearb_subteams_count(self, tmp_path):
        """A partial CSV: Eng has sub-teams only in LinearB, its members still go to Direct."""
        p = _csv(tmp_path, "name,email,group1\nBob,bob@x.com,Eng\n")
        state = [{"id": 1, "name": "Eng", "parent_id": None},
                 {"id": 3, "name": "Platform", "parent_id": 1}]
        teams_api, users_api = _apis(state)

        def _create(payload):
            state.append({"id": 4, "name": "Eng (Direct)", "parent_id": 1})
            return {}
        teams_api.create_and_wait.side_effect = _create
        users_api.list.return_value = [
            {"id": 12, "name": "Bob", "email": "bob@x.com", "team_membership": []}]
        cmd_teams_sync_hierarchical_csv(teams_api, users_api, p, dry_run=False, direct=True)
        sent = teams_api.create_and_wait.call_args[0][0]
        assert [(t["name"], t["parent_team"]) for t in sent] == [("Eng (Direct)", "Eng")]
        assert teams_api.add_members.call_args[0][0] == 4

    def test_existing_direct_team_membership_matched_case_insensitively(self, tmp_path):
        p = _csv(tmp_path,
                 "name,email,group1,team\n"
                 "Ann,ann@x.com,Eng,Platform\n"
                 "Bob,bob@x.com,Eng,\n")
        teams_api, users_api = _apis([
            {"id": 1, "name": "Eng", "parent_id": None},
            {"id": 3, "name": "Platform", "parent_id": 1},
            {"id": 4, "name": "eng (direct)", "parent_id": 1},
        ])
        users_api.list.return_value = [
            {"id": 11, "name": "Ann", "email": "ann@x.com", "team_membership": [{"name": "PLATFORM"}]},
            {"id": 12, "name": "Bob", "email": "bob@x.com", "team_membership": [{"name": "eng (direct)"}]},
        ]
        cmd_teams_sync_hierarchical_csv(teams_api, users_api, p, dry_run=False, direct=True)
        teams_api.create_and_wait.assert_not_called()
        teams_api.add_members.assert_not_called()


class TestInputErrors:

    def test_no_hierarchy_columns_raises(self, tmp_path):
        p = _csv(tmp_path, "name,email,department\nAnn,ann@x.com,Eng\n")
        with pytest.raises(linearb_ops.HierarchyInputError, match="No hierarchy columns"):
            _parse_hierarchical_csv(p)

    def test_no_hierarchy_columns_stops_sync_before_api_calls(self, tmp_path):
        p = _csv(tmp_path, "name,email\nAnn,ann@x.com\n")
        teams_api, users_api = MagicMock(), MagicMock()
        with pytest.raises(linearb_ops.HierarchyInputError):
            cmd_teams_sync_hierarchical_csv(teams_api, users_api, p, dry_run=True)
        teams_api.list.assert_not_called()

    def test_empty_csv_is_still_nothing_to_do(self, tmp_path):
        p = _csv(tmp_path, "name,email,team\n")
        assert _parse_hierarchical_csv(p) == ([], [])


# ── Sync: re-parenting ───────────────────────────────────────────────────────

def _apis(teams):
    teams_api, users_api = MagicMock(), MagicMock()
    teams_api.list.side_effect = lambda *a, **k: iter([dict(t) for t in teams])
    users_api.list.return_value = []
    return teams_api, users_api


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    monkeypatch.setattr(linearb_ops.time, "sleep", lambda *_: None)


class TestReparent:

    def test_wrong_parent_is_patched(self, tmp_path):
        p = _csv(tmp_path, "name,email,group1,team\n"
                           "Ann,ann@x.com,Eng,Platform\n")
        teams_api, users_api = _apis([
            {"id": 1, "name": "Eng", "parent_id": None},
            {"id": 2, "name": "Product", "parent_id": None},
            {"id": 3, "name": "Platform", "parent_id": 2},
        ])
        cmd_teams_sync_hierarchical_csv(teams_api, users_api, p, dry_run=False)
        teams_api.update.assert_called_once_with(3, parent_team="Eng")

    def test_parent_casing_difference_not_patched(self, tmp_path):
        p = _csv(tmp_path, "name,email,group1,team\nAnn,ann@x.com,ENG,Platform\n")
        teams_api, users_api = _apis([
            {"id": 1, "name": "Eng", "parent_id": None},
            {"id": 3, "name": "Platform", "parent_id": 1},
        ])
        cmd_teams_sync_hierarchical_csv(teams_api, users_api, p, dry_run=False)
        teams_api.update.assert_not_called()

    def test_in_place_never_patches(self, tmp_path, caplog):
        p = _csv(tmp_path, "name,email,group1,team\nAnn,ann@x.com,Eng,Platform\n")
        teams_api, users_api = _apis([
            {"id": 1, "name": "Eng", "parent_id": None},
            {"id": 2, "name": "Product", "parent_id": None},
            {"id": 3, "name": "Platform", "parent_id": 2},
        ])
        with caplog.at_level(logging.INFO):
            cmd_teams_sync_hierarchical_csv(teams_api, users_api, p, dry_run=False, in_place=True)
        teams_api.update.assert_not_called()
        assert "left in place (--in-place)" in caplog.text

    def test_in_place_still_creates_missing(self, tmp_path):
        p = _csv(tmp_path, "name,email,group1,team\nAnn,ann@x.com,Eng,New Team\n")
        teams_api, users_api = _apis([{"id": 1, "name": "Eng", "parent_id": None}])
        teams_api.create_and_wait.return_value = {}
        cmd_teams_sync_hierarchical_csv(teams_api, users_api, p, dry_run=False, in_place=True)
        sent = teams_api.create_and_wait.call_args[0][0]
        assert [(t["name"], t["parent_team"]) for t in sent] == [("New Team", "Eng")]

    def test_moved_to_top_goes_under_root_container(self, tmp_path):
        """The API rejects parent_team=null (422): "top level"
        means directly under the tree's root container, e.g. 'All Teams'."""
        p = _csv(tmp_path,
                 "name,email,group1,team\n"
                 "Ann,ann@x.com,Eng,Platform\n"
                 "Bob,bob@x.com,Product,\n")
        teams_api, users_api = _apis([
            {"id": 100, "name": "All Teams", "parent_id": None},
            {"id": 1, "name": "Eng", "parent_id": 100},
            {"id": 2, "name": "Product", "parent_id": 1},       # CSV says top level
            {"id": 3, "name": "Platform", "parent_id": 1},
        ])
        cmd_teams_sync_hierarchical_csv(teams_api, users_api, p, dry_run=False, full_org=True)
        teams_api.update.assert_called_once_with(2, parent_team="All Teams")
        for c in teams_api.update.call_args_list:
            assert c.kwargs.get("parent_team") is not None

    def test_moved_to_top_when_parent_is_nested(self, tmp_path):
        p = _csv(tmp_path, "name,email,group1\nAnn,ann@x.com,Eng\n")
        teams_api, users_api = _apis([
            {"id": 9, "name": "Other Root", "parent_id": None},
            {"id": 8, "name": "Other Mid", "parent_id": 9},
            {"id": 1, "name": "Eng", "parent_id": 8},
        ])
        cmd_teams_sync_hierarchical_csv(teams_api, users_api, p, dry_run=False, full_org=True)
        teams_api.update.assert_called_once_with(1, parent_team="Other Root")

    def test_no_container_warns_and_skips(self, tmp_path, caplog):
        """Tree rooted at a CSV team: nowhere to move to, so no PATCH."""
        p = _csv(tmp_path,
                 "name,email,group1,team\n"
                 "Ann,ann@x.com,Eng,Platform\n"
                 "Bob,bob@x.com,Product,\n")
        teams_api, users_api = _apis([
            {"id": 1, "name": "Eng", "parent_id": None},
            {"id": 2, "name": "Product", "parent_id": 1},
            {"id": 3, "name": "Platform", "parent_id": 1},
        ])
        with caplog.at_level(logging.WARNING):
            cmd_teams_sync_hierarchical_csv(teams_api, users_api, p, dry_run=False, full_org=True)
        teams_api.update.assert_not_called()
        assert "no container to move it to" in caplog.text

    def test_failed_reparent_does_not_abort_sync(self, tmp_path, caplog):
        p = _csv(tmp_path,
                 "name,email,group1,team\n"
                 "Ann,ann@x.com,Eng,Platform\n"
                 "Bob,bob@x.com,Eng,Api\n")
        teams_api, users_api = _apis([
            {"id": 1, "name": "Eng", "parent_id": None},
            {"id": 2, "name": "Other", "parent_id": None},
            {"id": 3, "name": "Platform", "parent_id": 2},
            {"id": 4, "name": "Api", "parent_id": 2},
        ])
        teams_api.update.side_effect = [RuntimeError("422"), {}]
        users_api.list.return_value = [
            {"id": 11, "name": "Ann", "email": "ann@x.com", "team_membership": []},
            {"id": 12, "name": "Bob", "email": "bob@x.com", "team_membership": []},
        ]
        with caplog.at_level(logging.INFO):
            summary = cmd_teams_sync_hierarchical_csv(teams_api, users_api, p, dry_run=False)
        assert teams_api.update.call_count == 2
        assert "Could not re-parent 'Platform'" in caplog.text
        assert teams_api.add_members.call_count == 2      # memberships still synced
        assert summary == {"failed": 1}
        assert "finished with 1 failure(s)" in caplog.text
        assert "Hierarchical sync complete" not in caplog.text

    def test_rejected_team_creation_counts_as_failure(self, tmp_path, caplog):
        p = _csv(tmp_path, "name,email,group1,team\nAnn,ann@x.com,Eng,New\n")
        teams_api, users_api = _apis([{"id": 1, "name": "Eng", "parent_id": None}])
        teams_api.create_and_wait.return_value = {
            "status": "completed", "summary": {"total": 1, "successful": 0, "failed": 1},
            "errors": [{"name": "New", "error": "invalid"}]}
        with caplog.at_level(logging.INFO):
            summary = cmd_teams_sync_hierarchical_csv(teams_api, users_api, p, dry_run=False)
        assert summary == {"failed": 1}
        assert "1 of 1 team(s) rejected" in caplog.text
        assert "All teams created" not in caplog.text
        assert "Hierarchical sync complete" not in caplog.text

    def test_rejected_user_creation_counts_as_failure(self, tmp_path):
        p = _csv(tmp_path, "name,email,group1\nAnn,ann@x.com,Eng\n")
        teams_api, users_api = _apis([{"id": 1, "name": "Eng", "parent_id": None}])
        users_api.list.return_value = []
        users_api.create_and_wait.return_value = {"errors": [{"email": "ann@x.com", "error": "bad"}]}
        summary = cmd_teams_sync_hierarchical_csv(teams_api, users_api, p, dry_run=False)
        assert summary == {"failed": 1}

    def test_failed_membership_results_are_counted(self, tmp_path, caplog):
        p = _csv(tmp_path,
                 "name,email,group1\n"
                 "Ann,ann@x.com,Eng\n"
                 "Bob,bob@x.com,Eng\n"
                 "Cy,cy@x.com,Eng\n")
        teams_api, users_api = _apis([{"id": 1, "name": "Eng", "parent_id": None}])
        users_api.list.return_value = [
            {"id": i, "name": n, "email": f"{n.lower()}@x.com", "team_membership": []}
            for i, n in ((11, "Ann"), (12, "Bob"), (13, "Cy"))]
        teams_api.add_members.side_effect = [
            [{"user_identifier": 11, "status": "associated"}],
            [{"user_identifier": 12, "status": "not_found"}],
            RuntimeError("500"),
        ]
        with caplog.at_level(logging.INFO):
            summary = cmd_teams_sync_hierarchical_csv(teams_api, users_api, p, dry_run=False)
        assert teams_api.add_members.call_count == 3          # one failure doesn't stop the rest
        assert summary == {"failed": 2}
        assert "bob@x.com → 'Eng': not_found" in caplog.text
        assert "Could not add cy@x.com to 'Eng'" in caplog.text

    def test_dry_run_previews_memberships_on_pending_teams_and_users(self, tmp_path, caplog):
        p = _csv(tmp_path,
                 "name,email,group1,team\n"
                 "Ann,ann@x.com,Eng,New Team\n"
                 "Bob,bob@x.com,Eng,\n")
        teams_api, users_api = _apis([{"id": 1, "name": "Eng", "parent_id": None}])
        users_api.list.return_value = [
            {"id": 11, "name": "Ann", "email": "ann@x.com", "team_membership": []}]
        with caplog.at_level(logging.INFO):
            cmd_teams_sync_hierarchical_csv(teams_api, users_api, p, dry_run=True)
        assert "ann@x.com → New Team" in caplog.text and "[new team]" in caplog.text
        assert "bob@x.com → Eng" in caplog.text and "[new user]" in caplog.text
        assert "not found — skipping" not in caplog.text
        assert "No LinearB ID" not in caplog.text
        teams_api.add_members.assert_not_called()
        users_api.create_and_wait.assert_not_called()

    def test_clean_sync_reports_no_failures(self, tmp_path):
        p = _csv(tmp_path, "name,email,group1,team\nAnn,ann@x.com,Eng,Platform\n")
        teams_api, users_api = _apis([
            {"id": 1, "name": "Eng", "parent_id": None},
            {"id": 3, "name": "Platform", "parent_id": 1},
        ])
        assert cmd_teams_sync_hierarchical_csv(teams_api, users_api, p, dry_run=False) == {"failed": 0}

    # ── --full-org: partial vs whole-org CSVs ─────────────────────────

    _POC_TREE = [
        {"id": 100, "name": "All Teams", "parent_id": None},
        {"id": 1, "name": "Acme Corp", "parent_id": 100},
        {"id": 2, "name": "Engineering", "parent_id": 1},
        {"id": 3, "name": "Backend", "parent_id": 2},
    ]

    def test_partial_csv_keeps_top_column_parent_by_default(self, tmp_path, caplog):
        """A partial file covering one department must not pull it out of its parents."""
        p = _csv(tmp_path, "name,email,group1,team\nAnn,ann@x.com,Engineering,Backend\n")
        teams_api, users_api = _apis(self._POC_TREE)
        with caplog.at_level(logging.INFO):
            cmd_teams_sync_hierarchical_csv(teams_api, users_api, p, dry_run=False)
        teams_api.update.assert_not_called()
        assert "'Engineering' left under 'Acme Corp'" in caplog.text
        assert "--full-org" in caplog.text

    def test_partial_team_only_csv_keeps_parent(self, tmp_path):
        p = _csv(tmp_path, "name,email,team\nAnn,ann@x.com,Backend\n")
        teams_api, users_api = _apis(self._POC_TREE)
        cmd_teams_sync_hierarchical_csv(teams_api, users_api, p, dry_run=False)
        teams_api.update.assert_not_called()

    def test_full_org_moves_top_column_to_container(self, tmp_path):
        p = _csv(tmp_path, "name,email,group1,team\nAnn,ann@x.com,Engineering,Backend\n")
        teams_api, users_api = _apis(self._POC_TREE)
        cmd_teams_sync_hierarchical_csv(teams_api, users_api, p, dry_run=False, full_org=True)
        teams_api.update.assert_called_once_with(2, parent_team="All Teams")

    def test_other_reparents_run_without_full_org(self, tmp_path):
        """Only the top-column move is gated; deeper parent fixes always run."""
        p = _csv(tmp_path, "name,email,group1,team\nAnn,ann@x.com,Engineering,Backend\n")
        teams_api, users_api = _apis(self._POC_TREE[:3] + [
            {"id": 4, "name": "Frontend", "parent_id": 1},
            {"id": 3, "name": "Backend", "parent_id": 4},      # CSV says under Engineering
        ])
        cmd_teams_sync_hierarchical_csv(teams_api, users_api, p, dry_run=False)
        teams_api.update.assert_called_once_with(3, parent_team="Engineering")

    def test_several_parentless_teams_means_no_container(self, tmp_path, caplog):
        """'R&D' is a real top team, not a container: don't move 'Eng' under it."""
        p = _csv(tmp_path, "name,email,group1\nAnn,ann@x.com,Eng\n")
        teams_api, users_api = _apis([
            {"id": 9, "name": "R&D", "parent_id": None},
            {"id": 8, "name": "Sales", "parent_id": None},
            {"id": 7, "name": "Platform", "parent_id": 9},
            {"id": 1, "name": "Eng", "parent_id": 7},
        ])
        with caplog.at_level(logging.WARNING):
            cmd_teams_sync_hierarchical_csv(teams_api, users_api, p, dry_run=False, full_org=True)
        teams_api.update.assert_not_called()
        assert "no container to move it to" in caplog.text

    def test_top_level_container_left_alone(self, tmp_path):
        """A root team outside the CSV (e.g. 'All Teams') is not undone."""
        p = _csv(tmp_path, "name,email,group1,team\nAnn,ann@x.com,Eng,Platform\n")
        teams_api, users_api = _apis([
            {"id": 100, "name": "All Teams", "parent_id": None},
            {"id": 1, "name": "Eng", "parent_id": 100},
            {"id": 3, "name": "Platform", "parent_id": 1},
        ])
        cmd_teams_sync_hierarchical_csv(teams_api, users_api, p, dry_run=False)
        teams_api.update.assert_not_called()

    def test_dry_run_never_patches(self, tmp_path):
        p = _csv(tmp_path, "name,email,group1\nAnn,ann@x.com,Eng\n")
        teams_api, users_api = _apis([
            {"id": 9, "name": "A", "parent_id": None},
            {"id": 8, "name": "B", "parent_id": 9},
            {"id": 1, "name": "Eng", "parent_id": 8},
        ])
        cmd_teams_sync_hierarchical_csv(teams_api, users_api, p, dry_run=True, full_org=True)
        teams_api.update.assert_not_called()
        teams_api.create_and_wait.assert_not_called()

    def test_direct_team_created_and_member_added(self, tmp_path):
        p = _csv(tmp_path,
                 "name,email,group1,team\n"
                 "Ann,ann@x.com,Eng,Platform\n"
                 "Bob,bob@x.com,Eng,\n")
        state = [{"id": 1, "name": "Eng", "parent_id": None},
                 {"id": 3, "name": "Platform", "parent_id": 1}]
        teams_api, users_api = _apis(state)

        def _create(payload):
            state.append({"id": 4, "name": "Eng (Direct)", "parent_id": 1})
            return {}
        teams_api.create_and_wait.side_effect = _create
        users_api.list.return_value = [
            {"id": 11, "name": "Ann", "email": "ann@x.com", "team_membership": [{"name": "Platform"}]},
            {"id": 12, "name": "Bob", "email": "bob@x.com", "team_membership": []},
        ]
        cmd_teams_sync_hierarchical_csv(teams_api, users_api, p, dry_run=False, direct=True)
        sent = teams_api.create_and_wait.call_args[0][0]
        assert [(t["name"], t["parent_team"]) for t in sent] == [("Eng (Direct)", "Eng")]
        teams_api.add_members.assert_called_once()
        assert teams_api.add_members.call_args[0][0] == 4
        assert teams_api.add_members.call_args[1]["user_ids"][0]["id"] == 12


# ── Tree listing ─────────────────────────────────────────────────────────────

class TestTree:

    TEAMS = [
        {"id": 3, "name": "Platform", "parent_id": 1, "contributors": []},
        {"id": 1, "name": "Eng", "parent_id": None, "contributors": []},
        {"id": 2, "name": "Api", "parent_id": 1, "contributors": []},
        {"id": 5, "name": "Orphan", "parent_id": 999},
    ]
    USERS = [
        {"id": 1, "team_membership": [{"id": 3, "name": "Platform"}, {"id": 2, "name": "Api"}]},
        {"id": 2, "team_membership": [{"id": 3, "name": "Platform"}]},
        {"id": 3, "team_membership": None},
    ]

    def test_indented_sorted_with_counts(self):
        assert format_team_tree(self.TEAMS, team_member_counts(self.USERS)) == [
            "Eng  [1]",
            "    Api  [2]  (1 member)",
            "    Platform  [3]  (2 members)",
            "Orphan  [5]",
        ]

    def test_cycle_does_not_hang(self):
        teams = [{"id": 1, "name": "A", "parent_id": 2}, {"id": 2, "name": "B", "parent_id": 1}]
        lines = format_team_tree(teams, {})
        assert len(lines) == 2

    def test_cmd_list_tree(self, caplog):
        api = MagicMock()
        api.list.return_value = iter(self.TEAMS)

        class Args:
            search = None
            tree = True

        with caplog.at_level(logging.INFO):
            cmd_teams_list(api, Args(), MagicMock(list=MagicMock(return_value=self.USERS)))
        assert "    Platform  [3]  (2 members)" in caplog.text


# ── CLI ──────────────────────────────────────────────────────────────────────

class TestCli:

    def _run(self, monkeypatch, argv, result=None, error=None):
        monkeypatch.setattr(sys, "argv", ["linearb_ops.py"] + argv)
        monkeypatch.setattr(linearb_ops, "load_config", lambda *_: {})
        monkeypatch.setattr(linearb_ops, "resolve_secrets",
                            lambda cfg, mode: {"linearb_api_key": "k"})
        called = MagicMock(return_value=result or {"failed": 0}, side_effect=error)
        monkeypatch.setattr(linearb_ops, "cmd_teams_sync_hierarchical_csv", called)
        linearb_ops.main()
        return called

    def test_sync_hierarchy_args(self, monkeypatch):
        called = self._run(monkeypatch, [
            "--dry-run", "teams", "sync-hierarchy", "--csv", "f.csv",
            "--level-cols", "org", "team", "--direct", "--in-place", "--joined-at", "2025-01-01",
        ])
        _, _, path, dry_run = called.call_args[0]
        assert (path, dry_run) == ("f.csv", True)
        assert called.call_args[1] == dict(default_joined_at="2025-01-01", level_cols=["org", "team"],
                                           direct=True, in_place=True, full_org=False)

    def test_full_org_flag(self, monkeypatch):
        called = self._run(monkeypatch, ["teams", "sync-hierarchy", "--csv", "f.csv", "--full-org"])
        assert called.call_args[1]["full_org"] is True

    def test_bad_joined_at_exits_2_before_sync(self, monkeypatch):
        with pytest.raises(SystemExit) as e:
            self._run(monkeypatch, ["teams", "sync-hierarchy", "--csv", "f.csv", "--joined-at", "nope"])
        assert e.value.code == 2

    def test_unknown_column_exits_2(self, monkeypatch):
        with pytest.raises(SystemExit) as e:
            self._run(monkeypatch, ["teams", "sync-hierarchy", "--csv", "f.csv"],
                      error=linearb_ops.HierarchyInputError("Hierarchy column(s) not in CSV"))
        assert e.value.code == 2

    def test_partial_failure_exits_1(self, monkeypatch):
        with pytest.raises(SystemExit) as e:
            self._run(monkeypatch, ["teams", "sync-hierarchy", "--csv", "f.csv"],
                      result={"failed": 2})
        assert e.value.code == 1

    def test_success_exits_0(self, monkeypatch):
        self._run(monkeypatch, ["teams", "sync-hierarchy", "--csv", "f.csv"])   # no SystemExit

    def test_runtime_value_error_is_not_a_usage_error(self, monkeypatch):
        """e.g. requests' JSONDecodeError subclasses ValueError: it must surface
        with its traceback, not be reported as bad input with exit 2."""
        import requests
        err = requests.exceptions.JSONDecodeError("Expecting value", "", 0)
        with pytest.raises(requests.exceptions.JSONDecodeError):
            self._run(monkeypatch, ["teams", "sync-hierarchy", "--csv", "f.csv"], error=err)
