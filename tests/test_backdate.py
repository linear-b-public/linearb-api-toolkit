"""
tests/test_backdate.py
━━━━━━━━━━━━━━━━━━━━━━
Pillar: Compliance + Ease of Use
Tests for cmd_teams_backdate (backdate membership joined_at).

Key invariants:
  - dry_run=True never calls add_members.
  - Only PATCH (add_members) is used — never set_members (POST replaces the list).
  - Dates are only moved back, never forward; deleted users are skipped.
  - Writes are chunked at 100 user ids and sent with idempotent=True.
  - Non-"associated" results and chunk errors are reported, not swallowed.
"""

from unittest.mock import MagicMock

import pytest

from linearb_ops import cmd_teams_backdate, _members_list
from linearb.teams import TeamsAPI


def _member(uid, joined_at="2026-06-11", deleted_at=None):
    return {"id": uid, "email": f"u{uid}@x.com", "joined_at": joined_at, "deleted_at": deleted_at}


def _api(teams, members_by_team):
    api = MagicMock()
    api.list.return_value = iter(teams)
    api.get_members.side_effect = lambda tid: members_by_team.get(tid, [])
    api.add_members.side_effect = lambda tid, user_ids, idempotent: [
        {"team_id": tid, "user_identifier": u["id"], "joined_at": u["joined_at"], "status": "associated"}
        for u in user_ids
    ]
    return api


class TestBackdateDryRun:

    def test_dry_run_makes_no_writes(self):
        api = _api([{"id": 1, "name": "A"}], {1: [_member(10), _member(11)]})
        summary = cmd_teams_backdate(api, "2025-01-01", dry_run=True)
        api.add_members.assert_not_called()
        api.set_members.assert_not_called()
        assert summary["updated"] == 2


class TestBackdateLive:

    def test_patches_later_members_with_target_date(self):
        api = _api([{"id": 1, "name": "A"}], {1: [_member(10), _member(11)]})
        summary = cmd_teams_backdate(api, "2025-01-01", dry_run=False)
        api.add_members.assert_called_once_with(
            1,
            user_ids=[{"id": 10, "joined_at": "2025-01-01"}, {"id": 11, "joined_at": "2025-01-01"}],
            idempotent=True,
        )
        api.set_members.assert_not_called()
        assert summary["updated"] == 2 and summary["failed"] == []

    def test_never_moves_date_forward(self):
        members = [_member(10, "2024-06-01"), _member(11, "2025-01-01"), _member(12, "2025-03-01")]
        api = _api([{"id": 1, "name": "A"}], {1: members})
        summary = cmd_teams_backdate(api, "2025-01-01", dry_run=False)
        sent = api.add_members.call_args.kwargs["user_ids"]
        assert [u["id"] for u in sent] == [12]
        assert summary["already_ok"] == 2

    def test_skips_deleted_users(self):
        members = [_member(10), _member(11, deleted_at="2026-01-01T00:00:00")]
        api = _api([{"id": 1, "name": "A"}], {1: members})
        summary = cmd_teams_backdate(api, "2025-01-01", dry_run=False)
        assert [u["id"] for u in api.add_members.call_args.kwargs["user_ids"]] == [10]
        assert summary["skipped_deleted"] == 1

    def test_missing_or_unparseable_current_date_is_updated(self):
        members = [_member(10, joined_at=None), _member(11, joined_at="garbage")]
        api = _api([{"id": 1, "name": "A"}], {1: members})
        cmd_teams_backdate(api, "2025-01-01", dry_run=False)
        assert [u["id"] for u in api.add_members.call_args.kwargs["user_ids"]] == [10, 11]

    def test_chunks_at_100(self):
        api = _api([{"id": 1, "name": "A"}], {1: [_member(i) for i in range(1, 251)]})
        summary = cmd_teams_backdate(api, "2025-01-01", dry_run=False)
        sizes = [len(c.kwargs["user_ids"]) for c in api.add_members.call_args_list]
        assert sizes == [100, 100, 50]
        assert summary["updated"] == 250

    def test_empty_team_makes_no_call(self):
        api = _api([{"id": 1, "name": "Empty"}], {1: []})
        cmd_teams_backdate(api, "2025-01-01", dry_run=False)
        api.add_members.assert_not_called()

    def test_not_found_status_is_reported(self):
        api = _api([{"id": 1, "name": "A"}], {1: [_member(10), _member(11)]})
        api.add_members.side_effect = lambda tid, user_ids, idempotent: [
            {"user_identifier": 10, "status": "associated"},
            {"user_identifier": 11, "status": "not_found"},
        ]
        summary = cmd_teams_backdate(api, "2025-01-01", dry_run=False)
        assert summary["updated"] == 1
        assert summary["failed"] == [{"team": "A", "id": 11, "status": "not_found"}]

    def test_chunk_error_is_reported_and_other_teams_continue(self):
        api = _api([{"id": 1, "name": "A"}, {"id": 2, "name": "B"}],
                   {1: [_member(10)], 2: [_member(20)]})
        ok = api.add_members.side_effect

        def flaky(tid, user_ids, idempotent):
            if tid == 1:
                raise RuntimeError("boom")
            return ok(tid, user_ids, idempotent)

        api.add_members.side_effect = flaky
        summary = cmd_teams_backdate(api, "2025-01-01", dry_run=False)
        assert summary["updated"] == 1
        assert summary["failed"] == [{"team": "A", "id": 10, "status": "error"}]


class TestBackdateScopeAndValidation:

    def test_team_ids_limit_scope(self):
        api = _api([{"id": 1, "name": "A"}, {"id": 2, "name": "B"}],
                   {1: [_member(10)], 2: [_member(20)]})
        cmd_teams_backdate(api, "2025-01-01", dry_run=False, team_ids=[2])
        api.get_members.assert_called_once_with(2)

    @pytest.mark.parametrize("bad", ["2025-13-01", "01/01/2025", "", None])
    def test_invalid_date_raises_before_any_call(self, bad):
        api = _api([{"id": 1, "name": "A"}], {1: [_member(10)]})
        with pytest.raises(ValueError):
            cmd_teams_backdate(api, bad, dry_run=False)
        api.list.assert_not_called()


class TestMembersList:

    def test_plain_list(self):
        assert _members_list([{"id": 1}]) == [{"id": 1}]

    def test_wrapped_shapes(self):
        assert _members_list({"items": [{"id": 1}]}) == [{"id": 1}]
        assert _members_list({"contributors": []}) == []

    def test_unknown_shape(self):
        assert _members_list(None) == []


class TestAddMembersIdempotentFlag:

    def test_default_is_not_idempotent(self):
        client = MagicMock()
        TeamsAPI(client).add_members(5, user_ids=[{"id": 1}])
        assert client.patch.call_args.kwargs["idempotent"] is False

    def test_flag_is_passed_through(self):
        client = MagicMock()
        TeamsAPI(client).add_members(5, user_ids=[{"id": 1}], idempotent=True)
        assert client.patch.call_args.kwargs["idempotent"] is True
