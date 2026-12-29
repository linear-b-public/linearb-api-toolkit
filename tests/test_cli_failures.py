"""
tests/test_cli_failures.py
━━━━━━━━━━━━━━━━━━━━━━━━━━
Pillar: Compliance
Commands never report success when LinearB refused, delayed or skipped the work.

Key invariants:
  - A refused delete exits 1 (CLI) and never prints "Done" (wizard).
  - A job still queued when we stop waiting is reported as pending, not a crash.
  - Flat sync treats team names case-insensitively, so it never creates a duplicate.
  - `teams members --add-email` never changes the join date of an existing member.
"""

import logging
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import requests

import linearb_ops
import wizard
from linearb.client import JobPendingError, LinearBClient

FORBIDDEN = RuntimeError("403 Client Error: Forbidden")
# As requests raises it: the reason is only in the response body
SYNCED = requests.HTTPError("400 Client Error: Bad Request for url: https://x/api/v2/teams/8",
                            response=MagicMock(text='{"detail": "Unsupported type of team"}'))


@pytest.fixture
def cli(monkeypatch, caplog):
    """Run linearb_ops.main() with mocked APIs; returns the exit code."""
    caplog.set_level(logging.INFO)
    teams_api, users_api = MagicMock(), MagicMock()
    monkeypatch.setattr(linearb_ops, "load_config", lambda *_: {"linearb_api_key": "k"})
    monkeypatch.setattr(linearb_ops, "resolve_secrets", lambda cfg, mode: cfg)
    monkeypatch.setattr(linearb_ops, "LinearBClient", MagicMock())
    monkeypatch.setattr(linearb_ops, "TeamsAPI", lambda c: teams_api)
    monkeypatch.setattr(linearb_ops, "UsersAPI", lambda c: users_api)
    monkeypatch.setattr(linearb_ops.time, "sleep", lambda *_: None)

    def run(*argv):
        monkeypatch.setattr(sys, "argv", ["linearb_ops.py", *argv])
        try:
            linearb_ops.main()
        except SystemExit as e:
            return e.code
        return 0

    return SimpleNamespace(run=run, teams=teams_api, users=users_api)


def _csv(tmp_path, text):
    p = tmp_path / "in.csv"
    p.write_text(text)
    return str(p)


# ── Refused deletes ───────────────────────────────────────────────────────────

class TestRefusedDeletes:

    def test_users_delete_exits_1_and_tries_every_row(self, cli, tmp_path):
        cli.users.find_by_email.return_value = {"id": 7}
        cli.users.delete.side_effect = [FORBIDDEN, True]
        assert cli.run("users", "delete", "--csv", _csv(tmp_path, "email\na@x.com\nb@x.com\n")) == 1
        assert cli.users.delete.call_count == 2

    def test_teams_delete_exits_1(self, cli, tmp_path):
        cli.teams.find_by_name.return_value = {"id": 7}
        cli.teams.delete.side_effect = FORBIDDEN
        assert cli.run("teams", "delete", "--csv", _csv(tmp_path, "name\nDev\n")) == 1

    @pytest.mark.parametrize("users_error,teams_error", [(FORBIDDEN, None), (None, FORBIDDEN)])
    def test_combined_delete_exits_1(self, cli, tmp_path, users_error, teams_error):
        cli.users.find_by_email.return_value = {"id": 7}
        cli.teams.find_by_name.return_value = {"id": 8}
        cli.users.delete.side_effect, cli.teams.delete.side_effect = users_error, teams_error
        assert cli.run("delete", "--csv", _csv(tmp_path, "email,team\na@x.com,Dev\n")) == 1
        cli.teams.delete.assert_called_once()       # a refused user doesn't stop the teams

    def test_success_not_found_and_synced_exit_0(self, cli, tmp_path):
        p = _csv(tmp_path, "email,team\na@x.com,Dev\n")
        cli.users.find_by_email.return_value = None
        cli.teams.find_by_name.return_value = {"id": 8}
        cli.teams.delete.side_effect = RuntimeError("unsupported type")
        assert cli.run("delete", "--csv", p) == 0
        assert cli.run("users", "delete", "--csv", p) == 0

    @pytest.mark.parametrize("argv", [("teams", "delete"), ("delete",)])
    def test_synced_team_reason_in_response_body_is_a_skip(self, cli, tmp_path, argv):
        cli.teams.find_by_name.return_value = {"id": 8}
        cli.teams.delete.side_effect = SYNCED
        assert cli.run(*argv, "--csv", _csv(tmp_path, "team\nDev\n")) == 0

    def test_wizard_synced_team_is_a_skip(self, tmp_path, capsys):
        teams_api = MagicMock()
        teams_api.delete.side_effect = SYNCED
        with patch("builtins.input", side_effect=[_csv(tmp_path, "name\nDev\n"), "yes"]):
            wizard._do_bulk_team_delete(teams_api=teams_api)
        out = capsys.readouterr().out
        assert "Skipped 'Dev'" in out and "failed" not in out

    def test_dry_run_exits_0(self, cli, tmp_path):
        cli.users.delete.side_effect = FORBIDDEN
        assert cli.run("--dry-run", "users", "delete", "--csv", _csv(tmp_path, "email\na@x.com\n")) == 0
        cli.users.delete.assert_not_called()

    @pytest.mark.parametrize("handler,text", [("_do_bulk_user_delete", "email\na@x.com\n"),
                                              ("_do_bulk_team_delete", "name\nDev\n")])
    def test_wizard_does_not_say_done(self, tmp_path, capsys, handler, text):
        teams_api, users_api = MagicMock(), MagicMock()
        for api in (teams_api, users_api):
            api.delete.side_effect = FORBIDDEN
        with patch("builtins.input", side_effect=[_csv(tmp_path, text), "yes"]):
            getattr(wizard, handler)(teams_api=teams_api, users_api=users_api)
        out = capsys.readouterr().out
        assert "1 delete(s) failed" in out and "Done!" not in out


# ── Jobs still queued ─────────────────────────────────────────────────────────

class TestPendingJob:

    def test_timeout_raises_pending(self):
        client = LinearBClient("k")
        with patch.object(client, "get", return_value={"status": "submitted"}), patch("time.sleep"), \
             pytest.raises(JobPendingError, match="finish later") as e:
            client.wait_for_job("j1", description="Team creation", timeout_seconds=0)
        assert e.value.job_id == "j1" and "submitted" in str(e.value)

    def test_message_does_not_claim_later_steps_were_skipped(self):
        # Flow migration records the error and carries on with later levels
        assert "not run" not in str(JobPendingError("Team creation", "j1", "timed out"))

    def test_reconcile_stops_at_a_pending_user_batch(self, cli, tmp_path, caplog):
        cli.users.list.side_effect = lambda *a, **k: iter([])
        cli.users.create_and_wait.side_effect = JobPendingError("User creation", "j1", "timed out")
        rows = "".join(f"P{i},p{i}@x.com\n" for i in range(10001))        # two batches
        assert cli.run("users", "reconcile", "--csv", _csv(tmp_path, "name,email\n" + rows),
                       "--create-missing", "--create-logins") == 1
        cli.users.create_and_wait.assert_called_once()
        assert "may still be running" in caplog.text

    def test_wizard_create_team_does_not_call_it_failed(self, capsys):
        teams_api = MagicMock()
        teams_api.create_and_wait.side_effect = JobPendingError("Team creation", "j1", "timed out")
        with patch("builtins.input", side_effect=["Dev", "", "", "yes"]), pytest.raises(JobPendingError):
            wizard._do_create_team(teams_api=teams_api)
        assert "Failed" not in capsys.readouterr().out

    def test_failed_job_is_not_pending(self):
        client = LinearBClient("k")
        with patch.object(client, "get", return_value={"status": "failed", "message": "no"}), \
             pytest.raises(RuntimeError) as e:
            client.wait_for_job("j1")
        assert not isinstance(e.value, JobPendingError)

    def test_flat_sync_exits_1_with_message(self, cli, tmp_path, caplog):
        cli.users.list.return_value = [{"id": 1, "name": "Ann", "email": "ann@x.com"}]
        cli.teams.list.return_value = []
        cli.teams.create_and_wait.side_effect = JobPendingError("Team creation", "j1", "timed out")
        assert cli.run("teams", "sync", "--csv", _csv(tmp_path, "name,email,team\nAnn,ann@x.com,Dev\n")) == 1
        assert "may still be running" in caplog.text and "j1" in caplog.text
        cli.teams.add_members.assert_not_called()


# ── Flat sync: names and preview ──────────────────────────────────────────────

class TestFlatSync:

    def _run(self, tmp_path, monkeypatch, caplog, text, teams=(), users=(), dry_run=False, created=()):
        caplog.set_level(logging.INFO)
        monkeypatch.setattr(linearb_ops.time, "sleep", lambda *_: None)
        teams_api, users_api = MagicMock(), MagicMock()
        teams_api.list.return_value, users_api.list.return_value = list(teams), list(users)
        teams_api.create_and_wait.side_effect = \
            lambda *_: setattr(teams_api.list, "return_value", [*teams, *created])
        linearb_ops.cmd_teams_sync_csv(teams_api, users_api, _csv(tmp_path, text), dry_run)
        return teams_api

    ANN = {"id": 1, "name": "Ann", "email": "ann@x.com", "team_membership": []}

    def test_other_casing_uses_existing_team(self, tmp_path, monkeypatch, caplog):
        api = self._run(tmp_path, monkeypatch, caplog, "name,email,team\nAnn,ann@x.com,backend\n",
                        teams=[{"id": 5, "name": "Backend"}], users=[self.ANN])
        api.create_and_wait.assert_not_called()
        assert api.add_members.call_args[0][0] == 5

    def test_other_casing_of_current_membership_is_noop(self, tmp_path, monkeypatch, caplog):
        ann = {**self.ANN, "team_membership": [{"name": "Backend"}]}
        api = self._run(tmp_path, monkeypatch, caplog, "name,email,team\nAnn,ann@x.com,BACKEND\n",
                        teams=[{"id": 5, "name": "Backend"}], users=[ann])
        api.add_members.assert_not_called()

    def test_two_casings_in_csv_create_one_team(self, tmp_path, monkeypatch, caplog):
        self_bob = {"id": 2, "name": "Bob", "email": "bob@x.com", "team_membership": []}
        api = self._run(tmp_path, monkeypatch, caplog,
                        "name,email,team\nAnn,ann@x.com,Dev\nBob,bob@x.com,dev\n",
                        users=[self.ANN, self_bob], created=[{"id": 9, "name": "Dev"}])
        assert [t["name"] for t in api.create_and_wait.call_args[0][0]] == ["Dev"]
        # Both people land in the team found by the re-fetch after creation
        assert [(c.args[0], c.kwargs["user_ids"][0]["id"]) for c in api.add_members.call_args_list] \
            == [(9, 1), (9, 2)]

    def test_dry_run_previews_new_users_and_teams(self, tmp_path, monkeypatch, caplog):
        api = self._run(tmp_path, monkeypatch, caplog, "name,email,team\nNew,new@x.com,Dev\n", dry_run=True)
        assert "new@x.com → Dev" in caplog.text and "[new user, new team]" in caplog.text
        assert "already up to date" not in caplog.text
        api.create_and_wait.assert_not_called()
        api.add_members.assert_not_called()

    def test_new_team_still_missing_after_creation_exits_1(self, cli, tmp_path, caplog):
        cli.users.list.return_value = [self.ANN]
        cli.teams.list.return_value = []
        assert cli.run("teams", "sync", "--csv", _csv(tmp_path, "name,email,team\nAnn,ann@x.com,Dev\n")) == 1
        assert "Team 'Dev' not found" in caplog.text

    @pytest.mark.parametrize("listed,expected", [
        ([], 2),                                                    # both skipped, both unconfirmed
        ([{"id": 5, "name": "Dev"}, {"id": 6, "name": "Ops"}], 2),  # both added, neither confirmed
        ([{"id": 5, "name": "Dev"}], 2),                            # one of each
    ])
    def test_failed_counts_rows_not_people(self, tmp_path, listed, expected):
        teams_api, users_api = MagicMock(), MagicMock()
        teams_api.list.return_value, users_api.list.return_value = listed, [self.ANN]
        text = "name,email,team\nAnn,ann@x.com,Dev\nAnn,ann@x.com,Ops\n"
        with patch("linearb_ops.time.sleep"):
            result = linearb_ops.cmd_teams_sync_csv(teams_api, users_api, _csv(tmp_path, text), False)
        assert result == {"failed": expected}

    def test_complete_sync_exits_0(self, cli, tmp_path):
        ann = {**self.ANN, "team_membership": []}
        cli.users.list.return_value = [ann]
        cli.teams.list.return_value = [{"id": 5, "name": "Dev"}]
        cli.teams.add_members.side_effect = lambda *a, **k: ann["team_membership"].append({"name": "Dev"})
        assert cli.run("teams", "sync", "--csv", _csv(tmp_path, "name,email,team\nAnn,ann@x.com,dev\n")) == 0

    def test_skipped_rows_are_not_up_to_date(self, tmp_path, monkeypatch, caplog):
        split = [{"id": i, "name": "Ann", "email": None, "team_membership": [], "connected_users":
                  {"contributors": [{"origin_id": i, "email": "ann@x.com"}]}} for i in (1, 2)]
        self._run(tmp_path, monkeypatch, caplog, "name,email,team\nAnn,ann@x.com,Dev\n",
                  teams=[{"id": 5, "name": "Dev"}], users=split, dry_run=True)
        assert "1 skipped" in caplog.text and "already up to date" not in caplog.text


# ── teams members --add-email ─────────────────────────────────────────────────

class TestAddEmail:

    ARGS = ("teams", "members", "--team-id", "5", "--add-email", "Ann@x.com")

    def _entry(self, cli):
        return cli.teams.add_members.call_args.kwargs["emails"][0]

    def test_defaults_to_one_year_ago(self, cli):
        cli.teams.get_members.return_value = []
        assert cli.run(*self.ARGS) == 0
        assert self._entry(cli)["joined_at"] == linearb_ops._default_joined_at()

    def test_existing_member_date_is_left_alone(self, cli):
        cli.teams.get_members.return_value = [{"id": 1, "email": "ann@x.com", "joined_at": "2026-01-01"}]
        assert cli.run(*self.ARGS) == 0
        cli.teams.add_members.assert_not_called()

    def test_deleted_member_can_be_added_again(self, cli):
        cli.teams.get_members.return_value = [{"id": 1, "email": "ann@x.com", "deleted_at": "2026-01-01"}]
        cli.run(*self.ARGS)
        cli.teams.add_members.assert_called_once()

    def test_explicit_date_is_sent_even_for_a_member(self, cli):
        cli.run(*self.ARGS, "--joined-at", "2024-02-03")
        assert self._entry(cli)["joined_at"] == "2024-02-03"
