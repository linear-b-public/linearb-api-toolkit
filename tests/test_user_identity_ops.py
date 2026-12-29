"""
tests/test_user_identity_ops.py
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Pillar: Compliance + Security + Ease of use
Merged-identity behaviour of the CLI commands and wizard:
  cmd_users_reconcile, cmd_users_primary, cmd_teams_prune,
  identity-aware matching in the team syncs and users create,
  UsersAPI.set_primary, read_csv invisible-character stripping,
  and wizard options [12]–[14].

Key invariants:
  - dry_run=True never writes.
  - A person whose email only lives on a merged identity is never re-created.
  - Split / wrongly-merged users are reported, never auto-created or assigned.
  - Output never contains emails that came from the API (domain only).
  - Wizard: dry-run first, only exact "yes" applies.
"""

import logging
import re
from unittest.mock import MagicMock, patch

import pytest

import linearb_ops
from linearb_ops import (
    cmd_teams_prune, cmd_teams_sync_csv, cmd_teams_sync_hierarchical_csv,
    cmd_users_create_from_csv, cmd_users_primary, cmd_users_reconcile, read_csv,
)
from linearb.users import UsersAPI


def _ident(origin_id, email=None, sensor_type_id=1, sensor_name="Github"):
    return {"id": origin_id, "origin_id": origin_id, "email": email,
            "sensor_type_id": sensor_type_id, "sensor_name": sensor_name}


def _user(uid, email=None, logins=(), contributors=(), teams=(), name=None):
    return {
        "id": uid, "email": email, "name": name or f"api-name-{uid}",
        "connected_users": {
            "platform_users": [{"id": o, "origin_id": o, "email": e} for o, e in logins],
            "contributors": list(contributors),
        },
        "team_membership": [{"id": t, "name": f"Team{t}"} for t in teams],
    }


def _users_api(users):
    api = MagicMock()
    api.list.side_effect = lambda *a, **k: iter(users)
    return api


def _csv(tmp_path, text, name="people.csv"):
    p = tmp_path / name
    p.write_text(text, encoding="utf-8")
    return str(p)


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    monkeypatch.setattr(linearb_ops.time, "sleep", lambda *_: None)


# ── UsersAPI.set_primary ──────────────────────────────────────────────────────

def test_unmerge_posts_origin_ids_not_idempotent():
    client = MagicMock()
    UsersAPI(client).unmerge(10, [2, 3])
    client.post.assert_called_once_with("/api/v1/users/10/unmerge", json={"users": [2, 3]})


def test_set_primary_posts_origin_id_not_idempotent():
    # The user id changes to the new primary's origin_id on success, so a
    # re-send to the old id would fail: the client must not auto-retry it
    client = MagicMock()
    UsersAPI(client).set_primary(10, 77)
    client.post.assert_called_once_with(
        "/api/v1/users/10/primary-user", json={"primary_user": 77})


def test_set_primaries_verifies_ambiguous_outcomes_by_rereading():
    from linearb.client import AmbiguousWriteError
    users_api = MagicMock()
    amb = AmbiguousWriteError("POST", "/x", "read timeout")
    # user 1 → 11 applied despite the timeout; user 2 → 22 not applied; user 3 → 33 hard fail
    users_api.set_primary.side_effect = [amb, amb, RuntimeError("400"), None]
    users_api.list.return_value = [{"id": 11}, {"id": 2}]
    ok, failed = linearb_ops._set_primaries(
        users_api, [("a", 1, 11), ("b", 2, 22), ("c", 3, 33), ("d", 4, 44)])
    assert ok == 2  # d directly, a verified
    assert sorted(k for k, _ in failed) == ["b", "c"]
    users_api.list.assert_called_once()


def test_create_users_without_summary_subtracts_rejected_items():
    users_api = MagicMock()
    users_api.create_and_wait.return_value = {
        "status": "completed", "errors": [{"email": "b@x.com", "error": "bad"}]}
    summary = {"failed": []}
    payload = [{"name": "A", "email": "a@x.com"}, {"name": "B", "email": "b@x.com"}]
    assert linearb_ops._create_users(users_api, payload, False, "user", summary) == 1
    assert [f["email"] for f in summary["failed"]] == ["b@x.com"]


# ── Team names: LinearB rejects format chars; person names keep them ──────────

def test_teams_api_cleans_names_on_create_update_and_find():
    from linearb.teams import TeamsAPI
    client = MagicMock()
    client.paginate.return_value = iter([{"id": 5, "name": "AB"}])
    api = TeamsAPI(client)
    api.create([{"name": "A\u200cB", "parent_team": "P\u200dQ", "color": "#fff"}])
    assert client.post.call_args.kwargs["json"] == [{"name": "AB", "parent_team": "PQ", "color": "#fff"}]
    api.update(5, name="A\u200bB", parent_team="P\u200cQ")
    assert client.patch.call_args.kwargs["json"] == {"name": "AB", "parent_team": "PQ"}
    assert api.find_by_name("A\u200cB")["id"] == 5


def test_create_and_wait_returns_job_status():
    from linearb.teams import TeamsAPI
    client = MagicMock()
    client.post.return_value = {"job_id": "j"}
    client.wait_for_job.return_value = {"status": "completed", "summary": {"successful": 1}}
    assert TeamsAPI(client).create_and_wait([{"name": "X"}])["summary"]["successful"] == 1
    assert UsersAPI(client).create_and_wait([{"name": "X", "email": "x@x.com"}])["status"] == "completed"


@pytest.mark.parametrize("fn", [cmd_teams_sync_csv, cmd_teams_sync_hierarchical_csv])
def test_sync_csv_team_name_with_zwnj_matches_cleaned_team(tmp_path, fn):
    """CSV team 'De\u200cv' must create/look up 'Dev' — the name LinearB actually stores."""
    p = _csv(tmp_path, "name,email,team\nAnn,ann@x.com,De\u200cv\n")
    teams_api, users_api = _teams_api(), _users_api([_user(1, email="ann@x.com")])
    fn(teams_api, users_api, p, dry_run=False)
    teams_api.create_and_wait.assert_not_called()          # 'Dev' already exists
    assert teams_api.add_members.call_args.args[0] == 10


def test_reconcile_rename_keeps_zwnj_in_person_name(tmp_path):
    """the users endpoint stores ZWNJ/ZWJ in person names."""
    name = "\u0645\u06cc\u200c\u062e\u0648\u0627\u0647\u0645"
    users_api = _users_api([_user(1, email="a@x.com", name="old")])
    cmd_users_reconcile(users_api, _csv(tmp_path, f"name,email\n{name},a@x.com\n"),
                        dry_run=False, rename=True)
    users_api.update.assert_called_once_with(1, name=name)


def test_reconcile_counts_job_rejections_as_failures(tmp_path):
    users_api = _users_api([])
    users_api.create_and_wait.return_value = {
        "status": "completed", "summary": {"total": 2, "successful": 1, "failed": 1},
        "errors": [{"email": "b@x.com", "error": "Invalid input"}]}
    s = cmd_users_reconcile(users_api, _csv(tmp_path, "name,email\nAnn,a@x.com\nBob,b@x.com\n"),
                            dry_run=False, create_missing=True)
    assert s["created"] == 1
    assert s["failed"] == [{"email": "b@x.com", "action": "user", "error": "Invalid input"}]


# ── read_csv ──────────────────────────────────────────────────────────────────

def test_read_csv_keeps_zwnj_in_names_and_teams(tmp_path):
    name, team = "\u0645\u06cc\u200c\u0646\u0627", "\u0628\u0631\u200c\u0646\u0627\u0645\u0647"
    p = _csv(tmp_path, f"name,email,team\n{name},a@x.com,{team}\n")
    assert read_csv(p) == [{"name": name, "email": "a@x.com", "team": team}]


def test_read_csv_strips_invisible_chars_from_headers_and_values(tmp_path):
    p = _csv(tmp_path, "﻿name,em​ail\nAnn,ann​@x.com\n")
    assert read_csv(p) == [{"name": "Ann", "email": "ann@x.com"}]


# ── Syncs + users create: identity-aware matching ─────────────────────────────

def _teams_api():
    api = MagicMock()
    api.list.side_effect = lambda *a, **k: iter([{"id": 10, "name": "Dev", "parent_id": None}])
    return api


# Ann's address lives only on a merged GitHub identity (primary has no email).
_ANN_GIT_ONLY = _user(1, email=None, contributors=[_ident(1, "ann@x.com")])


@pytest.mark.parametrize("fn", [cmd_teams_sync_csv, cmd_teams_sync_hierarchical_csv])
def test_sync_matches_connected_identity_and_does_not_recreate(tmp_path, fn):
    p = _csv(tmp_path, "name,email,team\nAnn,ann@x.com,Dev\n")
    teams_api, users_api = _teams_api(), _users_api([_ANN_GIT_ONLY])
    fn(teams_api, users_api, p, dry_run=False)
    users_api.create_and_wait.assert_not_called()
    teams_api.add_members.assert_called_once()
    assert teams_api.add_members.call_args.args[0] == 10
    assert teams_api.add_members.call_args.kwargs["user_ids"][0]["id"] == 1


@pytest.mark.parametrize("fn", [cmd_teams_sync_csv, cmd_teams_sync_hierarchical_csv])
def test_sync_split_user_is_reported_not_created_or_assigned(tmp_path, fn, caplog):
    p = _csv(tmp_path, "name,email,team\nAnn,ann@x.com,Dev\n")
    split = [_user(1, contributors=[_ident(1, "ann@x.com")]),
             _user(2, contributors=[_ident(2, "ann@x.com")])]
    teams_api, users_api = _teams_api(), _users_api(split)
    fn(teams_api, users_api, p, dry_run=False)
    users_api.create_and_wait.assert_not_called()
    teams_api.add_members.assert_not_called()
    assert "split across LinearB users [1, 2]" in caplog.text


@pytest.mark.parametrize("fn", [cmd_teams_sync_csv, cmd_teams_sync_hierarchical_csv])
def test_sync_split_with_single_primary_match_uses_it(tmp_path, fn):
    p = _csv(tmp_path, "name,email,team\nAnn,ann@x.com,Dev\n")
    split = [_user(1, email="ann@x.com"), _user(2, contributors=[_ident(2, "ann@x.com")])]
    teams_api, users_api = _teams_api(), _users_api(split)
    fn(teams_api, users_api, p, dry_run=False)
    users_api.create_and_wait.assert_not_called()
    assert teams_api.add_members.call_args.kwargs["user_ids"][0]["id"] == 1


@pytest.mark.parametrize("fn", [cmd_teams_sync_csv, cmd_teams_sync_hierarchical_csv])
def test_sync_invalid_user_rows_skipped(tmp_path, fn, caplog):
    p = _csv(tmp_path, "name,email,team\nAnn,ann@x.com,Dev\nBob,bob@x.com,Dev\n")
    merged = _user(1, email="ann@x.com", contributors=[_ident(2, "bob@x.com")])
    teams_api, users_api = _teams_api(), _users_api([merged])
    fn(teams_api, users_api, p, dry_run=False)
    users_api.create_and_wait.assert_not_called()       # bob is NOT "missing"
    teams_api.add_members.assert_not_called()
    assert "matches several CSV emails" in caplog.text


def test_match_userlist_same_person_under_two_emails_matches_both_rows():
    # Reviewer repro: Alice's work + personal address are correctly merged
    lb = [{"id": 1, "name": "Alice", "email": "alice@acme.com", "team_membership": [],
           "connected_users": {
               "platform_users": [{"origin_id": 1, "email": "alice@acme.com"}],
               "contributors": [{"origin_id": 9, "email": "alice.personal@gmail.com", "sensor_type_id": 1}]}}]
    rows = [{"name": "Alice", "email": "alice@acme.com", "team": "BE"},
            {"name": "Alice", "email": "alice.personal@gmail.com", "team": "FE"}]
    linearb_ops._match_userlist(rows, lb)
    assert [(r["exists"], r["lb_id"]) for r in rows] == [(True, 1), (True, 1)]


@pytest.mark.parametrize("fn", [cmd_teams_sync_csv, cmd_teams_sync_hierarchical_csv])
def test_sync_same_person_under_two_emails_gets_memberships(tmp_path, fn):
    p = _csv(tmp_path, "name,email,team\nAnn Lee,ann@x.com,Dev\nann lee,ann@home.com,Dev\n")
    merged = _user(1, email="ann@x.com", contributors=[_ident(2, "ann@home.com")], name="Ann Lee")
    teams_api, users_api = _teams_api(), _users_api([merged])
    fn(teams_api, users_api, p, dry_run=False)
    users_api.create_and_wait.assert_not_called()
    # One membership for user 1, not one per row
    teams_api.add_members.assert_called_once()
    assert teams_api.add_members.call_args.kwargs["user_ids"][0]["id"] == 1


def test_flat_sync_same_person_renamed_once_from_first_row(tmp_path):
    p = _csv(tmp_path, "name,email,team\nAnn Lee,ann@x.com,Dev\nann lee,ann@home.com,Dev\n")
    merged = _user(1, email="ann@x.com", contributors=[_ident(2, "ann@home.com")], name="ann")
    users_api = _users_api([merged])
    cmd_teams_sync_csv(_teams_api(), users_api, p, dry_run=False)
    users_api.update.assert_called_once_with(1, name="Ann Lee")


@pytest.mark.parametrize("fn", [cmd_teams_sync_csv, cmd_teams_sync_hierarchical_csv])
def test_sync_same_person_blank_name_row_matches(tmp_path, fn):
    p = _csv(tmp_path, "name,email,team\nAnn,ann@x.com,Dev\n,ann@home.com,Dev\n")
    merged = _user(1, email="ann@x.com", contributors=[_ident(2, "ann@home.com")], name="Ann")
    teams_api, users_api = _teams_api(), _users_api([merged])
    fn(teams_api, users_api, p, dry_run=False)
    users_api.create_and_wait.assert_not_called()
    users_api.update.assert_not_called()
    teams_api.add_members.assert_called_once()


def test_users_create_skips_email_on_connected_identity(tmp_path):
    p = _csv(tmp_path, "name,email\nAnn,ann@x.com\nNew,new@x.com\n")
    users_api = _users_api([_ANN_GIT_ONLY])
    cmd_users_create_from_csv(users_api, p, dry_run=False)
    created = users_api.create_and_wait.call_args.args[0]
    assert [u["email"] for u in created] == ["new@x.com"]


# ── users reconcile ───────────────────────────────────────────────────────────

def _reconcile_org():
    return [
        # Ann: git-only (no LinearB login), CSV email on non-primary identity, name differs
        _user(1, email="ann@users.noreply.github.com",
              contributors=[_ident(1, "ann@users.noreply.github.com"), _ident(7, "ann@x.com")]),
        # Bob: split across two users
        _user(2, email="bob@x.com", logins=[(2, "bob@x.com")]),
        _user(3, contributors=[_ident(3, "bob@x.com")]),
    ]


_RECONCILE_CSV = "name,email\nAnn Smith,ann@x.com\nBob,bob@x.com\nCara,cara@x.com\n,nameless@x.com\n"


def test_reconcile_report_only_makes_no_writes(tmp_path):
    users_api = _users_api(_reconcile_org())
    s = cmd_users_reconcile(users_api, _csv(tmp_path, _RECONCILE_CSV), dry_run=False)
    assert (s["resolved"], s["unresolved"], s["split"], s["invalid"]) == (1, 2, 1, 0)
    users_api.create_and_wait.assert_not_called()
    users_api.set_primary.assert_not_called()
    users_api.update.assert_not_called()


def test_reconcile_dry_run_with_all_fixes_makes_no_writes(tmp_path):
    users_api = _users_api(_reconcile_org())
    s = cmd_users_reconcile(users_api, _csv(tmp_path, _RECONCILE_CSV), dry_run=True,
                            rename=True, set_primary=True, create_missing=True, create_logins=True)
    assert (s["created"], s["logins_created"], s["primary_set"], s["renamed"]) == (1, 1, 1, 1)
    users_api.create_and_wait.assert_not_called()
    users_api.set_primary.assert_not_called()
    users_api.update.assert_not_called()


def test_reconcile_applies_fixes_in_order(tmp_path):
    org = _reconcile_org()
    users_api = _users_api(org)
    calls = []
    users_api.create_and_wait.side_effect = lambda batch: calls.append(("create", [u["email"] for u in batch]))
    users_api.set_primary.side_effect = lambda uid, oid: calls.append(("primary", uid, oid))
    users_api.update.side_effect = lambda uid, **f: calls.append(("rename", uid, f["name"]))

    s = cmd_users_reconcile(users_api, _csv(tmp_path, _RECONCILE_CSV), dry_run=False,
                            rename=True, set_primary=True, create_missing=True, create_logins=True)
    assert calls == [
        ("create", ["cara@x.com"]),             # nameless@x.com skipped: no name
        ("create", ["ann@x.com"]),              # LinearB login for git-only Ann
        ("primary", 1, 7),
        ("rename", 1, "Ann Smith"),
    ]
    assert s["failed"] == []
    assert users_api.list.call_count == 2       # re-fetched after the primary change


def test_reconcile_records_failures_and_continues(tmp_path):
    users_api = _users_api(_reconcile_org())
    users_api.set_primary.side_effect = RuntimeError("boom")
    s = cmd_users_reconcile(users_api, _csv(tmp_path, _RECONCILE_CSV), dry_run=False,
                            rename=True, set_primary=True)
    assert [f["action"] for f in s["failed"]] == ["primary"]
    users_api.update.assert_called_once()       # rename still ran


def test_reconcile_rejects_bad_role(tmp_path):
    with pytest.raises(ValueError):
        cmd_users_reconcile(MagicMock(), _csv(tmp_path, _RECONCILE_CSV), True, role="owner")


def test_reconcile_empty_csv(tmp_path):
    users_api = MagicMock()
    s = cmd_users_reconcile(users_api, _csv(tmp_path, "name,email\n"), dry_run=False)
    assert s["resolved"] == 0
    users_api.list.assert_not_called()


# ── users reconcile --unmerge-invalid ─────────────────────────────────────────

def _wrongly_merged():
    # Ann (primary) and Bob merged into one user; Bob's GitHub identity is origin 2
    return _user(1, email="ann@x.com", contributors=[_ident(1, "ann@x.com"), _ident(2, "bob@x.com")])


def _after_unmerge():
    return [_user(1, email="ann@x.com", contributors=[_ident(1, "ann@x.com")]),
            _user(2, email="bob@x.com", contributors=[_ident(2, "bob@x.com")])]


_AB_CSV = "name,email\nAnn,ann@x.com\nBob,bob@x.com\n"


def test_unmerge_invalid_off_by_default(tmp_path, caplog):
    users_api = _users_api([_wrongly_merged()])
    s = cmd_users_reconcile(users_api, _csv(tmp_path, _AB_CSV), dry_run=False)
    assert s["invalid"] == 1 and s["unmerged"] == 0
    users_api.unmerge.assert_not_called()
    assert "--unmerge-invalid" in caplog.text


def test_unmerge_invalid_dry_run_makes_no_writes(tmp_path):
    users_api = _users_api([_wrongly_merged()])
    s = cmd_users_reconcile(users_api, _csv(tmp_path, _AB_CSV), dry_run=True, unmerge_invalid=True)
    assert s["unmerged"] == 1
    users_api.unmerge.assert_not_called()


def test_unmerge_invalid_splits_then_rematches(tmp_path):
    state = {"users": [_wrongly_merged()]}
    users_api = MagicMock()
    users_api.list.side_effect = lambda *a, **k: iter(state["users"])
    users_api.unmerge.side_effect = lambda uid, ids: state.update(users=_after_unmerge())
    s = cmd_users_reconcile(users_api, _csv(tmp_path, _AB_CSV), dry_run=False,
                            unmerge_invalid=True, rename=True)
    users_api.unmerge.assert_called_once_with(1, [2])
    assert s["unmerged"] == 1 and s["failed"] == []
    # After re-fetch both people resolve on their own → both renamed to CSV names
    renamed = sorted(c.args[0] for c in users_api.update.call_args_list)
    assert renamed == [1, 2]


def test_unmerge_invalid_skips_when_no_safe_keeper(tmp_path, caplog):
    u = _user(1, email="carl@x.com", contributors=[_ident(2, "ann@x.com"), _ident(3, "bob@x.com")])
    users_api = _users_api([u])
    s = cmd_users_reconcile(users_api, _csv(tmp_path, _AB_CSV), dry_run=False, unmerge_invalid=True)
    users_api.unmerge.assert_not_called()
    assert s["unmerged"] == 0 and "can't tell who keeps it" in caplog.text


def test_unmerge_invalid_keeps_same_person_under_two_emails(tmp_path, caplog):
    # One person listed with work + personal address, already merged correctly
    users_api = _users_api([_wrongly_merged()])
    csv = "name,email\nAnn Lee,ann@x.com\nann lee,bob@x.com\n"
    s = cmd_users_reconcile(users_api, _csv(tmp_path, csv), dry_run=False, unmerge_invalid=True)
    users_api.unmerge.assert_not_called()
    assert s["unmerged"] == 0 and "may be one person" in caplog.text


def test_unmerge_invalid_skips_rows_without_names(tmp_path, caplog):
    users_api = _users_api([_wrongly_merged()])
    s = cmd_users_reconcile(users_api, _csv(tmp_path, "name,email\nAnn,ann@x.com\n,bob@x.com\n"),
                            dry_run=False, unmerge_invalid=True)
    users_api.unmerge.assert_not_called()
    assert s["unmerged"] == 0


def test_unmerge_invalid_splits_only_differently_named_rows(tmp_path):
    # Ann (primary) + Ann's personal address + Bob, all merged into user 1
    user = _user(1, email="ann@x.com", contributors=[
        _ident(1, "ann@x.com"), _ident(2, "bob@x.com"), _ident(3, "ann@home.com")])
    users_api = _users_api([user])
    csv = "name,email\nAnn,ann@x.com\nAnn,ann@home.com\nBob,bob@x.com\n"
    cmd_users_reconcile(users_api, _csv(tmp_path, csv), dry_run=False, unmerge_invalid=True)
    users_api.unmerge.assert_called_once_with(1, [2])


def test_unmerge_invalid_failure_recorded(tmp_path):
    users_api = _users_api([_wrongly_merged()])
    users_api.unmerge.side_effect = RuntimeError("400")
    s = cmd_users_reconcile(users_api, _csv(tmp_path, _AB_CSV), dry_run=False, unmerge_invalid=True)
    assert [f["action"] for f in s["failed"]] == ["unmerge"]


def test_unmerge_runs_before_other_fixes(tmp_path):
    state = {"users": [_wrongly_merged()]}
    calls = []
    users_api = MagicMock()
    users_api.list.side_effect = lambda *a, **k: iter(state["users"])
    def unmerge(uid, ids):
        calls.append("unmerge"); state.update(users=_after_unmerge())
    users_api.unmerge.side_effect = unmerge
    users_api.update.side_effect = lambda *a, **k: calls.append("rename")
    cmd_users_reconcile(users_api, _csv(tmp_path, _AB_CSV), dry_run=False,
                        unmerge_invalid=True, rename=True)
    assert calls[0] == "unmerge" and calls.count("rename") == 2


# ── users primary ─────────────────────────────────────────────────────────────

def _primary_org():
    return [
        _user(1, email="a@users.noreply.github.com", teams=[10],
              logins=[(5, "a@acme.com")], contributors=[_ident(1, "a@users.noreply.github.com")]),
        _user(2, email="b@acme.com", teams=[11],
              logins=[(2, "b@acme.com")], contributors=[_ident(8, "b@acme.com")]),
    ]


def test_primary_dry_run_plans_without_writes():
    users_api = _users_api(_primary_org())
    s = cmd_users_primary(users_api, MagicMock(), ["linearb", "git"], dry_run=True)
    assert s["planned"] == 1
    users_api.set_primary.assert_not_called()


def test_primary_applies():
    users_api = _users_api(_primary_org())
    s = cmd_users_primary(users_api, MagicMock(), ["linearb"], dry_run=False)
    users_api.set_primary.assert_called_once_with(1, 5)
    assert s["updated"] == 1 and s["failed"] == []


def test_primary_scoped_to_team_subtree():
    teams_api = MagicMock()
    teams_api.list.side_effect = lambda *a, **k: iter([
        {"id": 9, "name": "Eng", "parent_id": None},
        {"id": 10, "name": "Web", "parent_id": 9},
        {"id": 11, "name": "Sales", "parent_id": None},
    ])
    users_api = _users_api(_primary_org())
    s = cmd_users_primary(users_api, teams_api, ["linearb"], dry_run=True, team_names=["eng"])
    assert s["users"] == 1 and s["planned"] == 1


def test_primary_unknown_team_raises():
    teams_api = MagicMock()
    teams_api.list.side_effect = lambda *a, **k: iter([])
    with pytest.raises(ValueError, match="not found"):
        cmd_users_primary(_users_api([]), teams_api, ["linearb"], True, team_names=["Nope"])


def test_primary_requires_priority():
    with pytest.raises(ValueError):
        cmd_users_primary(_users_api(_primary_org()), MagicMock(), [], dry_run=True)


def test_primary_list_sources():
    s = cmd_users_primary(_users_api(_primary_org()), MagicMock(), None, True, list_sources=True)
    assert s["sources"] == {"linearb": 2, "git (Github)": 2}


def test_primary_warns_on_unknown_token(caplog):
    cmd_users_primary(_users_api(_primary_org()), MagicMock(), ["gitlab"], dry_run=True)
    assert "priority 'gitlab' matches no identity" in caplog.text


# ── teams prune ───────────────────────────────────────────────────────────────

def _prune_org():
    return [
        _user(1, email="a@acme.com", teams=[10]),
        _user(2, email="dev@users.noreply.github.com", teams=[10],
              contributors=[_ident(9, "dev@acme.com")]),               # kept via identity
        _user(3, email=None, teams=[10, 11]),                          # bot
        _user(4, email="p@gmail.com", teams=[11]),                     # personal
    ]


def test_prune_dry_run_makes_no_writes():
    teams_api, users_api = MagicMock(), _users_api(_prune_org())
    s = cmd_teams_prune(teams_api, users_api, ["acme.com"], dry_run=True)
    assert s["planned"] == 3
    teams_api.remove_member.assert_not_called()


def test_prune_removes_only_outsiders():
    teams_api, users_api = MagicMock(), _users_api(_prune_org())
    s = cmd_teams_prune(teams_api, users_api, ["@ACME.com"], dry_run=False)
    removed = sorted(c.args for c in teams_api.remove_member.call_args_list)
    assert removed == [(10, 3), (11, 3), (11, 4)]
    assert s["removed"] == 3 and s["failed"] == []


def test_prune_refuses_domain_nobody_has():
    teams_api, users_api = MagicMock(), _users_api(_prune_org())
    with pytest.raises(ValueError, match="check the domain spelling"):
        cmd_teams_prune(teams_api, users_api, ["acme.co"], dry_run=False)
    teams_api.remove_member.assert_not_called()


def test_prune_requires_domain():
    with pytest.raises(ValueError):
        cmd_teams_prune(MagicMock(), MagicMock(), ["  "], dry_run=True)


def test_prune_records_failures():
    teams_api, users_api = MagicMock(), _users_api(_prune_org())
    teams_api.remove_member.side_effect = [True, RuntimeError("x"), True]
    s = cmd_teams_prune(teams_api, users_api, ["acme.com"], dry_run=False)
    assert s["removed"] == 2 and len(s["failed"]) == 1


# ── PII: API-sourced emails never appear in full ──────────────────────────────

_EMAIL_RE = r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"


@pytest.mark.parametrize("run", [
    lambda: cmd_users_primary(_users_api(_primary_org()), MagicMock(), ["linearb"], dry_run=True),
    lambda: cmd_teams_prune(MagicMock(), _users_api(_prune_org()), ["acme.com"], dry_run=True),
])
def test_primary_and_prune_never_log_api_emails(run, caplog, capsys):
    caplog.set_level(logging.DEBUG)
    run()
    out = caplog.text + capsys.readouterr().out
    assert not re.findall(_EMAIL_RE, out)
    assert "api-name-" not in out


# ── CLI wiring ────────────────────────────────────────────────────────────────

def test_parser_accepts_new_subcommands():
    p = linearb_ops.build_parser()
    a = p.parse_args(["users", "reconcile", "--csv", "f.csv", "--set-primary", "--rename"])
    assert a.set_primary and a.rename and not a.create_missing and a.role == "viewer"
    assert not a.unmerge_invalid
    assert p.parse_args(["users", "reconcile", "--csv", "f", "--unmerge-invalid"]).unmerge_invalid
    a = p.parse_args(["users", "primary", "--priority", "linearb", "git", "--domain", "acme.com",
                      "--team", "Eng"])
    assert a.priority == ["linearb", "git"] and a.domain == ["acme.com"] and a.teams == ["Eng"]
    a = p.parse_args(["teams", "prune", "--domain", "acme.com", "--domain", "b.io"])
    assert a.domain == ["acme.com", "b.io"] and a.teams is None
    with pytest.raises(SystemExit):
        p.parse_args(["teams", "prune"])                 # --domain required


# ── Wizard [12]–[14]: dry-run first, only exact "yes" applies ─────────────────

def _summary_reconcile(**kw):
    base = {"unmerged": 0, "created": 0, "logins_created": 0, "primary_set": 1, "renamed": 0, "failed": []}
    return {**base, **kw}


class TestWizardReconcile:

    def _run(self, tmp_path, answers):
        import wizard
        p = _csv(tmp_path, "name,email\nAnn,ann@x.com\n")
        calls = []
        def fake(users_api, path, dry_run, **opts):
            calls.append((dry_run, opts))
            return _summary_reconcile()
        with patch("wizard.cmd_users_reconcile", side_effect=fake), \
             patch("builtins.input", side_effect=[p, *answers]):
            wizard._do_user_reconcile(users_api=MagicMock())
        return calls

    def test_dry_run_then_apply_on_yes(self, tmp_path):
        calls = self._run(tmp_path, ["n", "n", "y", "n", "n", "yes"])
        assert [c[0] for c in calls] == [True, False]
        assert calls[1][1]["set_primary"] and not calls[1][1]["rename"]
        assert not calls[1][1]["unmerge_invalid"]

    def test_unmerge_only_runs_as_single_step(self, tmp_path):
        calls = self._run(tmp_path, ["n", "n", "n", "n", "y", "yes"])
        assert [(c[0], c[1]["unmerge_invalid"]) for c in calls] == [(True, True), (False, True)]
        assert not any(v for c in calls for k, v in c[1].items() if k != "unmerge_invalid")

    def test_unmerge_confirmed_separately_then_rest_replanned(self, tmp_path):
        # split: dry + real (unmerge only), then the other fixes: fresh dry + real
        calls = self._run(tmp_path, ["n", "n", "y", "n", "y", "yes", "yes"])
        assert [(c[0], c[1]["unmerge_invalid"], c[1]["set_primary"]) for c in calls] == [
            (True, True, False), (False, True, False), (True, False, True), (False, False, True)]

    def test_cancelling_the_split_stops_everything(self, tmp_path):
        calls = self._run(tmp_path, ["n", "n", "y", "n", "y", "no"])
        assert [c[0] for c in calls] == [True]

    def test_declining_rest_after_split_keeps_split_only(self, tmp_path):
        calls = self._run(tmp_path, ["n", "n", "y", "n", "y", "yes", "no"])
        assert [(c[0], c[1]["unmerge_invalid"]) for c in calls] == [(True, True), (False, True), (True, False)]

    @pytest.mark.parametrize("answer", ["no", "YES", "y", ""])
    def test_anything_but_exact_yes_cancels(self, tmp_path, answer):
        calls = self._run(tmp_path, ["n", "n", "y", "n", "n", answer])
        assert [c[0] for c in calls] == [True]

    def test_missing_file_makes_no_calls(self, tmp_path):
        import wizard
        with patch("wizard.cmd_users_reconcile") as m, \
             patch("builtins.input", side_effect=[str(tmp_path / "ghost.csv"), ""]):
            wizard._do_user_reconcile(users_api=MagicMock())
        m.assert_not_called()


class TestWizardPrimary:

    def test_dry_run_then_apply_on_yes(self):
        import wizard
        calls = []
        def fake(users_api, teams_api, priority, dry_run, **kw):
            calls.append((priority, dry_run, kw.get("list_sources", False)))
            return {"users": 1, "sources": {}, "planned": 1, "updated": 1, "failed": []}
        with patch("wizard.cmd_users_primary", side_effect=fake), \
             patch("builtins.input", side_effect=["", "LinearB, git", "acme.com", "yes"]):
            wizard._do_set_primary_identities(teams_api=MagicMock(), users_api=MagicMock())
        assert calls == [(None, True, True), (["linearb", "git"], True, False),
                         (["linearb", "git"], False, False)]

    def test_cancel(self):
        import wizard
        with patch("wizard.cmd_users_primary",
                   return_value={"planned": 1, "updated": 0, "failed": []}) as m, \
             patch("builtins.input", side_effect=["", "linearb", "", "nope"]):
            wizard._do_set_primary_identities(teams_api=MagicMock(), users_api=MagicMock())
        assert [c.kwargs["dry_run"] for c in m.call_args_list] == [True, True]   # sources + plan


class TestWizardPrune:

    def test_dry_run_then_apply_on_yes(self):
        import wizard
        with patch("wizard.cmd_teams_prune",
                   return_value={"planned": 2, "removed": 2, "failed": []}) as m, \
             patch("builtins.input", side_effect=["acme.com", "", "yes"]):
            wizard._do_prune_members(teams_api=MagicMock(), users_api=MagicMock())
        assert [c.kwargs["dry_run"] for c in m.call_args_list] == [True, False]

    def test_cancel(self):
        import wizard
        with patch("wizard.cmd_teams_prune",
                   return_value={"planned": 2, "removed": 0, "failed": []}) as m, \
             patch("builtins.input", side_effect=["acme.com", "", "Yes"]):
            wizard._do_prune_members(teams_api=MagicMock(), users_api=MagicMock())
        assert [c.kwargs["dry_run"] for c in m.call_args_list] == [True]

    def test_bad_domain_stops_before_confirm(self):
        import wizard
        with patch("wizard.cmd_teams_prune", side_effect=ValueError("check the domain spelling")) as m, \
             patch("builtins.input", side_effect=["acme.co", ""]):
            wizard._do_prune_members(teams_api=MagicMock(), users_api=MagicMock())
        assert m.call_count == 1
