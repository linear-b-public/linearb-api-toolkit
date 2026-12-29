"""
tests/test_repositories.py
━━━━━━━━━━━━━━━━━━━━━━━━━━
Pillar: Compliance + Ease of Use
Tests for linearb/repositories.py, linearb/git_scope.py, linearb/integrations.py,
toolkit_repos.py (CSV reading / matching / planning) and the `repos` commands.

Key invariants:
  - dry_run=True never PATCHes repos or team scopes.
  - PATCH is chunked at 100 repos and sent with idempotent=True.
  - GET pages with `page` (1-based), stops at `total` or an empty page.
  - Any reasonable repo identifier matches; a name matches only when unique.
  - A repo seen under two integrations is ambiguous, never picked arbitrarily.
  - Repos already in the wanted state / team scope are skipped (safe to re-run).
  - Every CSV row lands in the report with a status — nothing is silently dropped.
  - Team scope writes are additive only, and only for monitored repos.
"""

from unittest.mock import MagicMock

import pytest

import toolkit_repos as tr
from linearb.git_scope import TeamGitScopeAPI
from linearb.integrations import IntegrationsAPI
from linearb.repositories import RepositoriesAPI, normalize_url
from linearb_ops import build_parser, cmd_repos_from_csv, cmd_repos_health, cmd_repos_set_state_from_csv


def _repo(rid, name, state="discovered", org="acme", host="github.com", **extra):
    return {"id": rid, "name": name, "http_url": f"https://{host}/{org}/{name}.git", "state": state,
            "integration_id": 1, **extra}


def _write(tmp_path, text, name="repos.csv"):
    p = tmp_path / name
    p.write_text(text, encoding="utf-8")
    return str(p)


def _ids(repos):
    return [r["id"] for r in repos]


# ── API wrappers ──────────────────────────────────────────────────────────────

class TestRepositoriesAPI:

    def test_list_pages_with_page_param_until_total(self):
        client = MagicMock()
        pages = {1: {"items": [_repo(1, "a"), _repo(2, "b")], "total": 3},
                 2: {"items": [_repo(3, "c")], "total": 3}}
        client.get.side_effect = lambda path, params: pages[params["page"]]
        repos = RepositoriesAPI(client).list(integration_ids=[46264])
        assert _ids(repos) == [1, 2, 3]
        first = client.get.call_args_list[0].kwargs["params"]
        assert first["page_size"] == 100 and first["integration_ids"] == "46264"
        assert client.get.call_count == 2

    def test_list_dedupes_repo_repeated_across_pages(self):
        client = MagicMock()
        pages = {1: {"items": [_repo(1, "a"), _repo(2, "b")], "total": 4},
                 2: {"items": [_repo(2, "b"), _repo(3, "c")], "total": 4},
                 3: {"items": [_repo(4, "d")], "total": 4}}     # the repo the shift pushed along
        client.get.side_effect = lambda path, params: pages[params["page"]]
        assert _ids(RepositoriesAPI(client).list()) == [1, 2, 3, 4]
        assert client.get.call_count == 3

    def test_list_stops_on_empty_page(self):
        client = MagicMock()
        client.get.side_effect = [{"items": [_repo(1, "a")]}, {"items": []}]
        assert len(RepositoriesAPI(client).list()) == 1

    def test_set_state_chunks_at_100_and_is_idempotent(self):
        client = MagicMock()
        client.patch.side_effect = lambda path, json, idempotent: {
            "applied": [{"id": r["id"], "state": r["state"]} for r in json["repositories"]],
            "rejected": [],
        }
        result = RepositoriesAPI(client).monitor(list(range(1, 251)))
        sizes = [len(c.kwargs["json"]["repositories"]) for c in client.patch.call_args_list]
        assert sizes == [100, 100, 50]
        assert all(c.kwargs["idempotent"] is True for c in client.patch.call_args_list)
        assert len(result["applied"]) == 250

    def test_set_state_rejects_unsettable_state(self):
        with pytest.raises(ValueError):
            RepositoriesAPI(MagicMock()).set_state([1], "failing")

    def test_normalize_url(self):
        assert normalize_url(" HTTPS://github.com/Org/Repo.git/ ") == "https://github.com/org/repo"
        assert normalize_url(None) == ""


class TestScopeAndIntegrationsAPI:

    def test_add_repositories_is_additive_and_idempotent(self):
        client = MagicMock()
        TeamGitScopeAPI(client).add_repositories(7, [3, 3, 4])
        kw = client.patch.call_args.kwargs
        assert client.patch.call_args.args[0] == "/api/v1/git/config/teams/7/scope"
        assert kw["params"] == {"mode": "add"} and kw["idempotent"] is True
        assert kw["json"] == {"repository_ids": [3, 4]}

    def test_repository_ids(self):
        client = MagicMock()
        client.get.return_value = {"repositories": [{"id": 5}, {"id": 6}]}
        assert TeamGitScopeAPI(client).repository_ids(1) == {5, 6}

    def test_list_git_integrations(self):
        client = MagicMock()
        client.get.return_value = {"items": [{"id": 9, "provider": "github"}]}
        assert IntegrationsAPI(client).list_git()[0]["id"] == 9
        assert client.get.call_args.kwargs["params"] == {"type": "git"}


# ── URL canonicalization ──────────────────────────────────────────────────────

class TestCanonicalUrl:

    @pytest.mark.parametrize("url", [
        "https://github.com/acme/api.git",
        "HTTPS://GitHub.com/Acme/API/",
        "http://www.github.com/acme/api",
        "git@github.com:acme/api.git",
        "ssh://git@github.com:22/acme/api.git",
        "https://user:tok@github.com/acme/api",
        "https://github.com/acme/api/tree/main/src",
        "github.com/acme/api",
    ])
    def test_github_forms(self, url):
        assert tr.canonical_url(url) == "github.com/acme/api"

    @pytest.mark.parametrize("url", [
        "https://dev.azure.com/org/proj/_git/repo",
        "https://org@dev.azure.com/org/proj/_git/repo",
        "git@ssh.dev.azure.com:v3/org/proj/repo",
        "https://org.visualstudio.com/proj/_git/repo",
        "https://org.visualstudio.com/DefaultCollection/proj/_git/repo",
    ])
    def test_azure_devops_forms(self, url):
        assert tr.canonical_url(url) == "dev.azure.com/org/proj/_git/repo"

    def test_gitlab_subgroups_and_browser_urls(self):
        assert tr.canonical_url("https://gitlab.com/g/sub/repo/-/tree/main") == "gitlab.com/g/sub/repo"
        assert tr.canonical_url("git@gitlab.com:g/sub/repo.git") == "gitlab.com/g/sub/repo"

    def test_bitbucket_server_forms(self):
        a = tr.canonical_url("https://bb.acme.io/scm/proj/repo.git")
        b = tr.canonical_url("ssh://git@bb.acme.io:7999/proj/repo.git")
        c = tr.canonical_url("https://bb.acme.io/projects/PROJ/repos/repo/browse")
        assert a == b == c == "bb.acme.io/proj/repo"

    def test_bitbucket_server_with_context_path(self):
        a = tr.canonical_url("https://git.acme.com/bitbucket/scm/di_rd/zip-pick.git")
        b = tr.canonical_url("ssh://git@git.acme.com:7999/di_rd/zip-pick.git")
        c = tr.canonical_url("https://git.acme.com/bitbucket/projects/DI_RD/repos/zip-pick/browse")
        assert a == b == c == "git.acme.com/di_rd/zip-pick"


# ── Reading CSVs ──────────────────────────────────────────────────────────────

class TestReadCsv:

    def test_headers_normalized(self, tmp_path):
        rows = tr.read_repo_csv(_write(tmp_path, "Repository URL,Team Name\nhttps://github.com/acme/a,BE\n"))
        assert rows[0]["repository_url"] == "https://github.com/acme/a" and rows[0]["team_name"] == "BE"
        assert rows[0]["_line"] == 2

    def test_bom_comments_and_blank_lines(self, tmp_path):
        p = tmp_path / "bom.csv"
        p.write_bytes("﻿HTTP_URL\n# a comment\n\nhttps://github.com/acme/a.git\n".encode("utf-8"))
        rows = tr.read_repo_csv(str(p))
        assert [r["http_url"] for r in rows] == ["https://github.com/acme/a.git"]

    def test_headerless_list(self, tmp_path):
        rows = tr.read_repo_csv(_write(tmp_path, "acme/a\ngit@github.com:acme/b.git\n", "list.txt"))
        assert [r["repo"] for r in rows] == ["acme/a", "git@github.com:acme/b.git"]

    def test_headerless_list_with_word_header_drops_it(self, tmp_path):
        rows = tr.read_repo_csv(_write(tmp_path, "Repositories\nacme/a\nacme/b\n"))
        assert [r["repo"] for r in rows] == ["acme/a", "acme/b"]

    def test_unknown_multi_column_header_raises(self, tmp_path):
        with pytest.raises(ValueError, match="no recognizable column"):
            tr.read_repo_csv(_write(tmp_path, "foo,bar\n1,2\n"))


# ── Matching + planning ───────────────────────────────────────────────────────

class TestMatching:

    def test_url_ssh_and_case_insensitive(self):
        repos = [_repo(1, "Svc")]
        plan = tr.plan_repos([{"url": "git@GITHUB.com:acme/svc.git"}], repos, "monitored")
        assert _ids(plan["todo"]) == [1]
        assert plan["entries"][0]["matched_by"] == "url"

    def test_full_name_in_any_identifier_column(self):
        repos = [_repo(1, "api", org="a"), _repo(2, "api", org="b")]
        plan = tr.plan_repos([{"name": "b/api"}, {"repo": "A/API"}], repos, "monitored")
        assert _ids(plan["todo"]) == [2, 1]

    def test_bare_name_only_when_unique(self):
        repos = [_repo(1, "api", org="a"), _repo(2, "api", org="b"), _repo(3, "web")]
        plan = tr.plan_repos([{"name": "api"}, {"name": "WEB"}], repos, "monitored")
        assert plan["ambiguous"] == ["api"] and _ids(plan["todo"]) == [3]

    def test_url_present_never_falls_back_to_name(self):
        repos = [_repo(1, "api", org="other")]
        plan = tr.plan_repos([{"http_url": "https://github.com/acme/api", "name": "api"}], repos, "monitored")
        assert plan["todo"] == [] and plan["missing"] == ["https://github.com/acme/api"]

    def test_patterns_match_many(self):
        repos = [_repo(1, "svc-a"), _repo(2, "svc-b"), _repo(3, "web"), _repo(4, "svc-c", org="other")]
        plan = tr.plan_repos([{"full_name": "acme/svc-*"}], repos, "monitored")
        assert _ids(plan["todo"]) == [1, 2]
        plan = tr.plan_repos([{"repo": "svc-*"}], repos, "monitored")
        assert _ids(plan["todo"]) == [1, 2, 4]

    def test_pattern_matching_nothing_is_reported(self):
        plan = tr.plan_repos([{"repo": "acme/zzz-*"}], [_repo(1, "a")], "monitored")
        assert plan["missing"] == ["acme/zzz-*"]

    def test_id_wins_and_unknown_id_falls_back_to_url(self):
        repos = [_repo(1, "a"), _repo(2, "b")]
        plan = tr.plan_repos([{"id": "2"}, {"id": "999", "http_url": "https://github.com/acme/a"}],
                             repos, "monitored")
        assert _ids(plan["todo"]) == [2, 1]
        assert [e["matched_by"] for e in plan["entries"]] == ["id", "url"]

    def test_id_contradicting_url_is_conflict(self):
        repos = [_repo(1, "a"), _repo(2, "b")]
        plan = tr.plan_repos([{"id": "1", "url": "https://github.com/acme/b"}], repos, "monitored")
        assert plan["todo"] == [] and plan["entries"][0]["status"] == "conflict"

    def test_provider_id(self):
        repos = [_repo(1, "a", provider_id="R_kgDO1"), _repo(2, "b", provider_id="R_kgDO2")]
        plan = tr.plan_repos([{"provider_id": "r_kgdo2"}], repos, "monitored")
        assert _ids(plan["todo"]) == [2]

    def test_same_url_in_two_integrations_is_ambiguous(self):
        repos = [_repo(1, "a"), {**_repo(2, "a"), "integration_id": 2}]
        plan = tr.plan_repos([{"url": "https://github.com/acme/a"}], repos, "monitored")
        assert plan["ambiguous"] and plan["todo"] == []

    def test_integration_column_disambiguates_by_id_or_name(self):
        repos = [_repo(1, "a"), {**_repo(2, "a"), "integration_id": 2}]
        rows = [{"url": "https://github.com/acme/a", "integration": "2"}]
        assert _ids(tr.plan_repos(rows, repos, "monitored")["todo"]) == [2]
        rows = [{"url": "https://github.com/acme/a", "integration": "Old GitHub"}]
        plan = tr.plan_repos(rows, repos, "monitored", integrations_by_name={"old github": 1})
        assert _ids(plan["todo"]) == [1]
        plan = tr.plan_repos([{"url": "x/y", "integration": "nope"}], repos, "monitored")
        assert plan["invalid"] == ["nope"]

    def test_azure_short_full_name(self):
        repos = [{"id": 1, "name": "repo", "state": "discovered",
                  "http_url": "https://org@dev.azure.com/org/proj/_git/repo"}]
        plan = tr.plan_repos([{"repo": "proj/repo"}, {"repo": "org/proj/repo"}], repos, "monitored")
        assert _ids(plan["todo"]) == [1]


class TestPlanning:

    def test_already_monitored_and_failing_skipped(self):
        repos = [_repo(1, "a", "monitored"), _repo(2, "b", "failing"), _repo(3, "c")]
        plan = tr.plan_repos([{"http_url": r["http_url"]} for r in repos], repos, "monitored")
        assert _ids(plan["todo"]) == [3] and len(plan["already"]) == 2

    def test_unmonitor_targets_monitored_and_failing(self):
        repos = [_repo(1, "a", "monitored"), _repo(2, "b", "failing"), _repo(3, "c", "discovered")]
        plan = tr.plan_repos([{"http_url": r["http_url"]} for r in repos], repos, "not_monitored")
        assert _ids(plan["todo"]) == [1, 2]

    def test_action_column_and_default(self):
        repos = [_repo(1, "a"), _repo(2, "b", "monitored"), _repo(3, "c"), _repo(4, "d", "monitored")]
        rows = [{"repo": "acme/a", "action": "Monitor"}, {"repo": "acme/b", "action": "stop"},
                {"repo": "acme/c", "action": "skip"}, {"repo": "acme/d"}]
        plan = tr.plan_repos(rows, repos, use_action_column=True, default_action="not_monitored")
        assert plan["targets"] == {1: "monitored", 2: "not_monitored", 4: "not_monitored"}
        assert plan["skipped"] == 1

    def test_state_column_from_export_drives_apply(self):
        repos = [_repo(1, "a", "monitored"), _repo(2, "b")]
        rows = [{"id": "1", "state": "not_monitored"}, {"id": "2", "state": "monitored"}]
        plan = tr.plan_repos(rows, repos, use_action_column=True)
        assert plan["targets"] == {1: "not_monitored", 2: "monitored"}

    def test_bad_action_is_invalid_not_fatal(self):
        plan = tr.plan_repos([{"repo": "acme/a", "action": "maybe"}, {"repo": "acme/b"}],
                             [_repo(1, "a"), _repo(2, "b")], use_action_column=True)
        assert plan["invalid"] == ["acme/a"] and _ids(plan["todo"]) == [2]

    def test_both_monitor_and_unmonitor_is_conflict(self):
        repos = [_repo(1, "a", "monitored")]
        rows = [{"repo": "acme/a", "action": "monitor"}, {"repo": "acme/*", "action": "unmonitor"}]
        plan = tr.plan_repos(rows, repos, use_action_column=True)
        assert plan["todo"] == [] and plan["conflicts"]

    def test_duplicates_planned_once(self):
        repos = [_repo(1, "a")]
        plan = tr.plan_repos([{"http_url": repos[0]["http_url"]}, {"repo": "acme/a"}], repos, "monitored")
        assert _ids(plan["todo"]) == [1]
        assert [e["status"] for e in plan["entries"]] == ["todo", "duplicate"]

    def test_skip_failing_and_limit(self):
        repos = [_repo(i, f"r{i}") for i in range(1, 6)]
        rows = [{"http_url": r["http_url"], "state": "failing" if r["id"] == 1 else "active"} for r in repos]
        plan = tr.plan_repos(rows, repos, "monitored", skip_failing=True, limit=2)
        assert plan["skipped_failing"] == 1 and _ids(plan["todo"]) == [2, 3] and plan["limited"] == 2

    def test_pushed_since(self):
        repos = [_repo(1, "new", provider_last_pushed_at="2026-11-01T00:00:00Z"),
                 _repo(2, "old", provider_last_pushed_at="2025-01-01T00:00:00Z"),
                 _repo(3, "never")]
        since = tr.parse_since("2026-10-01")
        plan = tr.plan_repos([{"full_name": "*"}], repos, "monitored", pushed_since=since)
        assert _ids(plan["todo"]) == [1] and _ids(plan["stale"]) == [2, 3]

    def test_parse_since(self):
        assert tr.parse_since("2026-01-02").day == 2
        assert tr.parse_since("90d") < tr.parse_since("1d")
        with pytest.raises(ValueError):
            tr.parse_since("soon")

    def test_every_row_is_in_the_report(self):
        repos = [_repo(1, "a"), _repo(2, "x", org="o1"), _repo(3, "x", org="o2")]
        rows = [{"repo": "acme/a", "_line": 2}, {"repo": "gone", "_line": 3}, {"repo": "x", "_line": 4}]
        plan = tr.plan_repos(rows, repos, "monitored")
        assert [(e["line"], e["status"]) for e in plan["entries"]] == [
            (2, "todo"), (3, "not_visible"), (4, "ambiguous")]

    def test_team_assignments_only_monitored(self):
        repos = [_repo(1, "a", "monitored"), _repo(2, "b"), _repo(3, "c")]
        rows = [{"repo": "acme/a", "team": "BE;FE"}, {"repo": "acme/b", "team": "BE"}, {"repo": "acme/c"}]
        plan = tr.plan_repos(rows, repos, None, default_team="Ops")
        wanted = tr.team_assignments(plan)
        assert {t: [e["repo"]["id"] for e in es] for t, es in wanted.items()} == {"BE": [1], "FE": [1]}
        assert [e["team_status"] for e in plan["entries"]] == ["", "not_monitored", "not_monitored"]
        # being monitored now → qualifies once applied
        plan = tr.plan_repos(rows, repos, "monitored")
        assert set(e["repo"]["id"] for e in tr.team_assignments(plan, applied_ids={2})["BE"]) == {1, 2}


# ── Commands ──────────────────────────────────────────────────────────────────

def _api(repos, rejected_ids=()):
    api = MagicMock()
    api.list.return_value = repos
    api.set_state.side_effect = lambda ids, state: {
        "applied": [{"id": i, "state": state} for i in ids if i not in rejected_ids],
        "rejected": [{"id": i, "state": state, "code": "integration_not_available", "message": "x"}
                     for i in ids if i in rejected_ids],
    }
    return api


def _teams(*names):
    t = MagicMock()
    t.list.return_value = [{"id": i, "name": n} for i, n in enumerate(names, 100)]
    return t


class TestCommand:

    def test_dry_run_makes_no_writes(self, tmp_path):
        api, scope = _api([_repo(1, "a"), _repo(2, "b", "monitored")]), MagicMock()
        scope.repository_ids.return_value = set()
        path = _write(tmp_path, "repo,team\nacme/a,BE\nacme/b,BE\n")
        summary = cmd_repos_from_csv(api, path, "monitored", dry_run=True,
                                     teams_api=_teams("BE"), scope_api=scope)
        api.set_state.assert_not_called()
        scope.add_repositories.assert_not_called()
        assert summary["planned"] == 1 and summary["teams"]["added"] == 2

    def test_live_monitors_assigns_and_reports(self, tmp_path):
        api, scope = _api([_repo(1, "a"), _repo(2, "b"), _repo(3, "c", "monitored")], rejected_ids={2}), MagicMock()
        scope.repository_ids.return_value = {3}
        path = _write(tmp_path, "http_url,team\nhttps://github.com/acme/a.git,BE\n"
                                "https://github.com/acme/b.git,BE\nacme/c,be\nhttps://github.com/acme/gone.git,BE\n")
        report = str(tmp_path / "report.csv")
        summary = cmd_repos_from_csv(api, path, "monitored", dry_run=False, integration_ids=[46264],
                                     report=report, teams_api=_teams("BE"), scope_api=scope)
        api.list.assert_called_once_with(integration_ids=[46264])
        api.set_state.assert_called_once_with([1, 2], "monitored")
        scope.add_repositories.assert_called_once_with(100, [1])      # 2 rejected, 3 already in scope
        assert summary["applied"] == 1 and len(summary["rejected"]) == 1 and summary["missing"] == 1
        text = open(report).read()
        assert "changed" in text and "not_visible" in text
        assert "integration_not_available: its git integration is disconnected" in text
        assert "BE: already in scope" in text and "BE: added" in text

    def test_apply_unmonitors_before_monitoring(self, tmp_path):
        api = _api([_repo(1, "a"), _repo(2, "b", "monitored")])
        path = _write(tmp_path, "repo,action\nacme/a,monitor\nacme/b,unmonitor\n")
        cmd_repos_from_csv(api, path, "apply", dry_run=False)
        assert [c.args[1] for c in api.set_state.call_args_list] == ["not_monitored", "monitored"]

    def test_unmonitor_ignores_team_column(self, tmp_path):
        api, teams = _api([_repo(1, "a", "monitored")]), _teams("BE")
        path = _write(tmp_path, "repo,team\nacme/a,BE\n")
        summary = cmd_repos_set_state_from_csv(api, path, "not_monitored", dry_run=False, teams_api=teams)
        teams.list.assert_not_called()
        assert summary["applied"] == 1

    def test_assign_mode_never_changes_state(self, tmp_path):
        api, scope = _api([_repo(1, "a", "monitored"), _repo(2, "b")]), MagicMock()
        scope.repository_ids.return_value = set()
        path = _write(tmp_path, "acme/a\nacme/b\n", "list.txt")
        summary = cmd_repos_from_csv(api, path, "assign", dry_run=False, team="BE",
                                     teams_api=_teams("BE"), scope_api=scope)
        api.set_state.assert_not_called()
        scope.add_repositories.assert_called_once_with(100, [1])
        assert summary["teams"]["added"] == 1

    def test_unknown_team_reported_not_created(self, tmp_path):
        api, scope = _api([_repo(1, "a", "monitored")]), MagicMock()
        path = _write(tmp_path, "repo,team\nacme/a,Nope\n")
        summary = cmd_repos_from_csv(api, path, "assign", dry_run=False,
                                     teams_api=_teams("BE"), scope_api=scope)
        scope.add_repositories.assert_not_called()
        assert summary["teams"]["unknown_teams"] == ["Nope"]

    def test_scope_write_error_is_reported(self, tmp_path):
        api, scope = _api([_repo(1, "a", "monitored")]), MagicMock()
        scope.repository_ids.return_value = set()
        scope.add_repositories.side_effect = RuntimeError("HTTP 400")
        path = _write(tmp_path, "repo,team\nacme/a,BE\n")
        summary = cmd_repos_from_csv(api, path, "assign", dry_run=False,
                                     teams_api=_teams("BE"), scope_api=scope)
        assert summary["teams"]["errors"][0]["team"] == "BE"

    def test_match_with_pushed_since_needs_no_csv(self):
        api = _api([_repo(1, "a", provider_last_pushed_at="2099-01-01T00:00:00Z"), _repo(2, "b")])
        summary = cmd_repos_from_csv(api, None, "monitored", dry_run=True, pushed_since="30d")
        assert summary["planned"] == 1 and summary["stale"] == 1

    def test_nothing_to_do_skips_patch(self, tmp_path):
        api = _api([_repo(1, "a", "monitored")])
        summary = cmd_repos_from_csv(api, _write(tmp_path, "http_url\nhttps://github.com/acme/a.git\n"),
                                     "monitored", dry_run=False)
        api.set_state.assert_not_called()
        assert summary["already"] == 1

    def test_bad_inputs_raise_value_error(self, tmp_path):
        with pytest.raises(ValueError):
            cmd_repos_from_csv(_api([]), _write(tmp_path, "email,team\nx@y.com,BE\n"), "monitored", dry_run=True)
        with pytest.raises(ValueError):
            cmd_repos_from_csv(_api([]), None, "monitored", dry_run=True)
        with pytest.raises(ValueError):
            cmd_repos_set_state_from_csv(_api([]), None, "failing", dry_run=True)


class TestHealth:

    def test_findings_and_apply_ready_output(self, tmp_path):
        repos = [_repo(1, "fail", "failing", failing_reason="token expired"),
                 _repo(2, "stale", "monitored", provider_last_pushed_at="2020-01-01T00:00:00Z", has_webhook=True),
                 _repo(3, "hot", "discovered", provider_last_pushed_at="2099-01-01T00:00:00Z"),
                 _repo(4, "nohook", "monitored", provider_last_pushed_at="2099-01-01T00:00:00Z",
                       has_webhook=False, is_onprem=False)]
        integ = MagicMock()
        integ.list_git.return_value = [{"id": 9, "provider": "github", "state": "failing"}]
        out = str(tmp_path / "health.csv")
        result = cmd_repos_health(_api(repos), integ, stale_days=90, output=out)
        assert result["counts"] == {"failing_integration": 1, "failing": 1, "stale": 1,
                                    "active_unmonitored": 1, "no_webhook": 1}
        plan = tr.plan_repos(tr.read_repo_csv(out), repos, use_action_column=True)
        assert plan["targets"] == {2: "not_monitored", 3: "monitored"}


class TestCLI:

    def test_parser_accepts_repos_monitor(self):
        args = build_parser().parse_args(
            ["--dry-run", "repos", "monitor", "--csv", "r.csv", "--integration-id", "46264",
             "--skip-failing", "--limit", "10", "--report", "out.csv", "--pushed-since", "90d",
             "--team", "BE", "--match", "acme/*"])
        assert args.resource == "repos" and args.action == "monitor"
        assert args.integration_ids == [46264] and args.skip_failing and args.limit == 10
        assert args.match_patterns == ["acme/*"] and args.team == "BE"

    def test_parser_accepts_other_repo_actions(self):
        p = build_parser()
        assert p.parse_args(["repos", "list", "--state", "discovered", "--output", "x.csv"]).state == "discovered"
        assert p.parse_args(["repos", "apply", "--csv", "x", "--default-action", "skip"]).default_action == "skip"
        assert p.parse_args(["repos", "assign", "--csv", "x", "--team", "BE"]).team == "BE"
        assert p.parse_args(["repos", "health", "--stale-days", "30"]).stale_days == 30
        assert p.parse_args(["repos", "integrations"]).action == "integrations"


# ── Review fixes ───────────────────────────────────────────────────────

class TestReviewFixes:

    # matching

    def test_id_outside_row_integration_is_conflict(self):
        repos = [_repo(1, "api"), {**_repo(2, "api"), "integration_id": 2}]
        plan = tr.plan_repos([{"id": "1", "integration": "2"}], repos, "monitored")
        assert plan["todo"] == [] and plan["entries"][0]["status"] == "conflict"
        assert "integration" in plan["entries"][0]["reason"]
        ok = tr.plan_repos([{"id": "2", "integration": "2"}], repos, "monitored")
        assert _ids(ok["todo"]) == [2]

    def test_pattern_with_repo_under_two_integrations_is_ambiguous(self):
        repos = [_repo(1, "api"), {**_repo(2, "api"), "integration_id": 2}, _repo(3, "web")]
        plan = tr.plan_repos([{"full_name": "acme/*"}], repos, "monitored")
        assert plan["todo"] == [] and plan["entries"][0]["status"] == "ambiguous"
        assert "github.com/acme/api" in plan["entries"][0]["reason"]
        scoped = tr.plan_repos([{"full_name": "acme/*", "integration": "2"}], repos, "monitored")
        assert _ids(scoped["todo"]) == [2]

    def test_pattern_matching_several_distinct_repos_still_works(self):
        plan = tr.plan_repos([{"full_name": "acme/*"}], [_repo(1, "api"), _repo(2, "web")], "monitored")
        assert _ids(plan["todo"]) == [1, 2]

    def test_headerless_list_keeps_bare_name_on_first_line(self, tmp_path):
        rows = tr.read_repo_csv(_write(tmp_path, "api\nacme/web\n", "list.txt"))
        assert [r["repo"] for r in rows] == ["api", "acme/web"]

    def test_blank_repo_cell_is_reported_invalid(self, tmp_path):
        path = _write(tmp_path, "repo,team\nacme/a,BE\n,Backend\n")
        plan = tr.plan_repos(tr.read_repo_csv(path), [_repo(1, "a")], "monitored")
        bad = [e for e in plan["entries"] if e["status"] == "invalid"]
        assert len(bad) == 1 and bad[0]["line"] == 3 and "no repository value" in bad[0]["reason"]
        assert plan["invalid"] == ["line 3"]

    # credentials

    def test_redact_strips_userinfo_only_from_scheme_urls(self):
        assert tr.redact("https://user:tok@github.com/acme/api") == "https://github.com/acme/api"
        assert tr.redact("see ssh://git:pw@host/x and http://t@h/y") == "see ssh://host/x and http://h/y"
        assert tr.redact("git@github.com:acme/api.git") == "git@github.com:acme/api.git"

    def test_credential_url_never_reaches_report_or_logs(self, tmp_path, caplog):
        api = _api([_repo(1, "a")])
        path = _write(tmp_path, "url\nhttps://bob:s3cret@github.com/acme/a.git\n"
                                "https://bob:s3cret@github.com/acme/gone.git\n")
        report = str(tmp_path / "r.csv")
        with caplog.at_level("INFO"):
            summary = cmd_repos_from_csv(api, path, "monitored", dry_run=True, report=report)
        assert summary["planned"] == 1                       # still matched
        assert "s3cret" not in open(report).read() and "s3cret" not in caplog.text
        assert "https://github.com/acme/gone.git" in open(report).read()

    # partial PATCH failure

    def test_set_state_keeps_applied_chunks_when_a_later_call_fails(self):
        client = MagicMock()
        calls = []

        def patch(path, json, idempotent):
            calls.append(len(json["repositories"]))
            if len(calls) == 2:
                raise RuntimeError("HTTP 500")
            return {"applied": [{"id": r["id"]} for r in json["repositories"]], "rejected": []}
        client.patch.side_effect = patch
        out = RepositoriesAPI(client).set_state(list(range(1, 251)), "monitored")
        assert len(out["applied"]) == 100 and out["failed"] == list(range(101, 201))
        assert out["not_attempted"] == list(range(201, 251)) and "500" in str(out["error"])

    def test_failed_call_still_writes_report_and_skips_later_batches(self, tmp_path):
        api = MagicMock()
        api.list.return_value = [_repo(1, "a"), _repo(2, "b", "monitored")]

        def set_state(ids, state):
            if state == "not_monitored":
                return {"applied": [], "rejected": [], "failed": list(ids), "not_attempted": [],
                        "error": RuntimeError("timeout https://u:tok@x/y")}
            raise AssertionError("monitor batch must not run after an error")
        api.set_state.side_effect = set_state
        path = _write(tmp_path, "repo,action\nacme/a,monitor\nacme/b,unmonitor\n")
        report = str(tmp_path / "r.csv")
        summary = cmd_repos_from_csv(api, path, "apply", dry_run=False, report=report)
        assert summary["failed"] == 1 and summary["not_attempted"] == 1 and summary["error"]
        text = open(report).read()
        assert ",error," in text and "not_attempted" in text and "tok" not in text

    # report + exit status

    def test_two_teams_each_keep_their_result(self, tmp_path):
        api, scope = _api([_repo(1, "a", "monitored")]), MagicMock()
        scope.repository_ids.return_value = set()
        path = _write(tmp_path, "repo,team\nacme/a,Nope;BE\n")
        report = str(tmp_path / "r.csv")
        cmd_repos_from_csv(api, path, "assign", dry_run=False, report=report,
                           teams_api=_teams("BE"), scope_api=scope)
        text = open(report).read()
        assert "Nope: unknown team; BE: added" in text

    @pytest.mark.parametrize("summary, failed", [
        ({"invalid": 1}, True), ({"ambiguous": 1}, True), ({"conflicts": 1}, True),
        ({"teams": {"unknown_teams": ["X"]}}, True), ({"error": "boom"}, True),
        ({"not_attempted": 3}, True), ({"missing": 4, "already": 2}, False), ({}, False),
    ])
    def test_repos_run_failed(self, summary, failed):
        from linearb_ops import repos_run_failed
        assert repos_run_failed(summary) is failed

    def test_cli_exits_1_on_invalid_action(self, tmp_path, monkeypatch):
        import sys
        import linearb_ops
        path = _write(tmp_path, "repo,action\nacme/a,monitr\n")
        monkeypatch.setattr(sys, "argv", ["linearb_ops.py", "--dry-run", "repos", "apply", "--csv", path])
        monkeypatch.setattr(linearb_ops, "load_config", lambda *_: {})
        monkeypatch.setattr(linearb_ops, "resolve_secrets", lambda cfg, mode: {"linearb_api_key": "k"})
        monkeypatch.setattr(linearb_ops, "RepositoriesAPI", lambda client: _api([_repo(1, "a")]))
        with pytest.raises(SystemExit) as ex:
            linearb_ops.main()
        assert ex.value.code == 1

    # wizard

    def test_wizard_integration_picker_reprompts_on_bad_input(self, monkeypatch):
        import wizard
        items = [{"id": 11, "provider": "github", "name": "GH"}, {"id": 22, "provider": "gitlab", "name": "GL"}]
        monkeypatch.setattr(wizard, "IntegrationsAPI", lambda c: MagicMock(list_git=lambda: items))
        answers = iter(["5", "x", "2"])
        monkeypatch.setattr("builtins.input", lambda *_: next(answers))
        assert wizard._pick_git_integration(MagicMock()) == [22]
        answers2 = iter(["9", ""])
        monkeypatch.setattr("builtins.input", lambda *_: next(answers2))
        assert wizard._pick_git_integration(MagicMock()) is None

    def test_wizard_example_points_ids_to_id_column(self, capsys):
        import wizard
        wizard._show_repos_csv_example()
        out = capsys.readouterr().out
        assert "column named id" in out and "or a LinearB id" not in out


# ── More edge cases ─────────────────────────────────────────────

class TestReviewFixes2:

    # 1. no credentials in the "no recognizable column" error
    def test_headerless_error_redacts_url_credentials(self, tmp_path):
        path = _write(tmp_path, "https://bob:s3cr3t@github.com/acme/api,Backend\nacme/web,Frontend\n")
        with pytest.raises(ValueError) as ex:
            tr.read_repo_csv(path)
        assert "s3cr3t" not in str(ex.value) and "bob" not in str(ex.value)
        assert "github.com/acme/api" in str(ex.value)

    # 2. a failing team step after live repo writes still leaves a true report
    def test_team_list_failure_after_writes_keeps_report(self, tmp_path):
        api, teams, scope = _api([_repo(1, "a")]), _teams("BE"), MagicMock()
        teams.list.side_effect = RuntimeError("HTTP 503")
        path, report = _write(tmp_path, "repo,team\nacme/a,BE\n"), tmp_path / "out.csv"
        summary = cmd_repos_from_csv(api, path, "monitored", dry_run=False, teams_api=teams,
                                     scope_api=scope, report=str(report))
        assert summary["applied"] == 1
        assert summary["teams"]["errors"] and "couldn't list teams" in summary["teams"]["errors"][0]["error"]
        text = report.read_text()
        assert "couldn't list teams" in text and "would add" not in text
        from linearb_ops import repos_run_failed
        assert repos_run_failed(summary)

    def test_scope_read_failure_is_per_team(self, tmp_path):
        api, teams, scope = _api([_repo(1, "a", "monitored")]), _teams("BE", "FE"), MagicMock()
        scope.repository_ids.side_effect = lambda tid: (_ for _ in ()).throw(RuntimeError("HTTP 500")) if tid == 100 else set()
        path, report = _write(tmp_path, "repo,team\nacme/a,BE;FE\n"), tmp_path / "out.csv"
        summary = cmd_repos_from_csv(api, path, "monitored", dry_run=False, teams_api=teams,
                                     scope_api=scope, report=str(report))
        scope.add_repositories.assert_called_once_with(101, [1])
        assert [e["team"] for e in summary["teams"]["errors"]] == ["BE"]
        text = report.read_text()
        assert "BE: error — couldn't read scope" in text and "FE: added" in text

    def test_report_written_even_if_team_step_raises(self, tmp_path, monkeypatch):
        import linearb_ops
        monkeypatch.setattr(linearb_ops, "_assign_teams", MagicMock(side_effect=KeyError("boom")))
        api, report = _api([_repo(1, "a")]), tmp_path / "out.csv"
        path = _write(tmp_path, "repo,team\nacme/a,BE\n")
        with pytest.raises(KeyError):
            cmd_repos_from_csv(api, path, "monitored", dry_run=False, teams_api=_teams("BE"),
                               scope_api=MagicMock(), report=str(report))
        assert report.exists() and "acme/a" in report.read_text()

    # 3. provider id under two integrations, nothing else in the row → ambiguous
    def test_provider_id_in_two_integrations_is_ambiguous(self):
        repos = [_repo(1, "a", provider_id="777"), _repo(2, "a", host="gitlab.com", provider_id="777", integration_id=2)]
        plan = tr.plan_repos([{"provider_id": "777", "_line": 2}], repos, "monitored")
        assert plan["ambiguous"] == ["777"] and not plan["missing"]
        assert "integration" in plan["entries"][0]["reason"]

    def test_provider_id_in_two_integrations_resolved_by_integration_column(self):
        repos = [_repo(1, "a", provider_id="777"), _repo(2, "a", host="gitlab.com", provider_id="777", integration_id=2)]
        plan = tr.plan_repos([{"provider_id": "777", "integration": "2", "_line": 2}], repos, "monitored")
        assert _ids(plan["todo"]) == [2]

    def test_provider_id_in_two_integrations_falls_back_to_url(self):
        repos = [_repo(1, "a", provider_id="777"), _repo(2, "a", host="gitlab.com", provider_id="777", integration_id=2)]
        plan = tr.plan_repos([{"provider_id": "777", "url": "https://gitlab.com/acme/a", "_line": 2}], repos, "monitored")
        assert _ids(plan["todo"]) == [2]

    # 4. an integration id from another org's export doesn't block the URL match
    def test_foreign_integration_id_falls_back_to_url(self):
        row = {"id": "9001", "http_url": "https://github.com/acme/a.git", "integration_id": "11", "_line": 2}
        plan = tr.plan_repos([row], [_repo(1, "a", integration_id=22)], "monitored",
                             integrations_by_name={"#22": 22, "github": 22})
        assert _ids(plan["todo"]) == [1]
        assert "integration 11 isn't in this org" in plan["entries"][0]["reason"]

    def test_known_integration_id_still_scopes(self):
        repos = [_repo(1, "a", integration_id=22), _repo(2, "b", integration_id=33)]
        plan = tr.plan_repos([{"http_url": "https://github.com/acme/a.git", "integration_id": "33", "_line": 2}],
                             repos, "monitored")
        assert plan["missing"] and not plan["todo"]

    def test_integration_known_from_integrations_list_still_scopes(self):
        # integration 44 exists in the org but has no repos listed: still a real filter
        plan = tr.plan_repos([{"http_url": "https://github.com/acme/a.git", "integration_id": "44", "_line": 2}],
                             [_repo(1, "a", integration_id=22)], "monitored", integrations_by_name={"gh2": 44})
        assert plan["missing"] and not plan["todo"]

    # 5. browser links on a custom-domain host resolve to the discovered repo
    @pytest.mark.parametrize("link", [
        "https://git.acme.com/acme/api/tree/main",
        "https://git.acme.com/acme/api/blob/main/src/app.py",
        "https://git.acme.com/acme/api/pulls",
        "git.acme.com/acme/api/commits/main",
    ])
    def test_enterprise_browser_link_matches(self, link):
        plan = tr.plan_repos([{"url": link, "_line": 2}], [_repo(1, "api", host="git.acme.com")], "monitored")
        assert _ids(plan["todo"]) == [1]

    def test_enterprise_browser_link_with_id_is_not_a_conflict(self):
        row = {"id": "1", "url": "https://git.acme.com/acme/api/tree/main", "_line": 2}
        plan = tr.plan_repos([row], [_repo(1, "api", host="git.acme.com")], "monitored")
        assert _ids(plan["todo"]) == [1] and not plan["conflicts"]

    def test_gitlab_subgroup_named_like_browser_segment_is_not_cut(self):
        # gitlab.com/acme/tree/api is a real repo in subgroup "tree", not acme/... + browser path
        repos = [_repo(1, "api", host="gitlab.com", org="acme/tree")]
        plan = tr.plan_repos([{"url": "https://gitlab.com/acme/tree/api", "_line": 2}], repos, "monitored")
        assert _ids(plan["todo"]) == [1]
        assert tr.resolve_url_key("gitlab.com/acme/tree/api", {"gitlab.com/acme/tree/api"}) == "gitlab.com/acme/tree/api"


# ── More edge cases ──────────────────────────────────────────────

class TestReviewFixes3:

    # 1. an integration id is only "foreign" when the org's integration list says so
    def test_integration_id_without_catalog_keeps_scoping(self):
        # no integration list: integration 44 can't be called foreign, so it still filters
        plan = tr.plan_repos([{"http_url": "https://github.com/acme/a.git", "integration_id": "44", "_line": 2}],
                             [_repo(1, "a", integration_id=22)], "monitored")
        assert plan["missing"] and not plan["todo"]

    def test_unnamed_or_repo_less_integration_still_scopes(self):
        catalog = {"#22": 22, "#44": 44}           # 44 exists (no name, no repos listed)
        plan = tr.plan_repos([{"http_url": "https://github.com/acme/a.git", "integration_id": "44", "_line": 2}],
                             [_repo(1, "a", integration_id=22)], "monitored", integrations_by_name=catalog)
        assert plan["missing"] and not plan["todo"]

    def test_catalog_fetched_for_numeric_ids_including_invalid(self):
        import linearb_ops
        client = MagicMock()
        client.get.return_value = {"items": [{"id": 22, "name": "GH"}, {"id": 44}]}
        out = linearb_ops._integrations_by_name(client, [{"integration_id": "44"}])
        params = client.get.call_args.kwargs.get("params") or client.get.call_args.args[1]
        assert params == {"type": "git", "include_invalid": "true"}
        assert set(out.values()) == {22, 44} and out["gh"] == 22
        assert linearb_ops._integrations_by_name(client, [{"url": "x"}]) is None

    def test_filtered_out_integration_is_not_treated_as_foreign(self, tmp_path):
        # --integration-id 22 hides integration 44's repos; a row scoped to 44 must not touch 22's repo
        import linearb_ops
        api = _api([_repo(1, "a", integration_id=22)])
        api.client.get.return_value = {"items": [{"id": 22, "name": "GH"}, {"id": 44, "name": "GL"}]}
        path = _write(tmp_path, "url,integration_id\nhttps://github.com/acme/a.git,44\n")
        summary = linearb_ops.cmd_repos_from_csv(api, path, "monitored", dry_run=False, integration_ids=[22])
        api.set_state.assert_not_called()
        assert summary.get("missing")

    # 2. a non-blank action that isn't recognised is invalid, never the default
    @pytest.mark.parametrize("value", ["-", "?", "  -  ", "n/a"])
    def test_placeholder_action_is_invalid(self, value):
        plan = tr.plan_repos([{"repo": "acme/a", "action": value, "_line": 2}], [_repo(1, "a")], None,
                             use_action_column=True, default_action="monitored")
        assert plan["invalid"] and not plan["todo"]

    def test_blank_action_uses_default(self):
        plan = tr.plan_repos([{"repo": "acme/a", "action": "  ", "_line": 2}], [_repo(1, "a")], None,
                             use_action_column=True, default_action="monitored")
        assert _ids(plan["todo"]) == [1]

    # 3. Bitbucket Server rewrites never touch GitLab namespaces
    def test_gitlab_scm_group_is_kept(self):
        assert tr.canonical_url("https://gitlab.com/acme/scm/platform/api.git") == "gitlab.com/acme/scm/platform/api"
        assert tr.canonical_url("https://gitlab.acme.io/acme/projects/x/repos/y") == "gitlab.acme.io/acme/projects/x/repos/y"

    def test_gitlab_url_does_not_match_unrelated_repo(self):
        repos = [_repo(1, "api", host="gitlab.com", org="platform", provider="gitlab")]
        plan = tr.plan_repos([{"url": "https://gitlab.com/acme/scm/platform/api.git", "_line": 2}], repos, "monitored")
        assert plan["missing"] and not plan["todo"]

    def test_self_hosted_gitlab_known_from_provider(self):
        repos = [_repo(1, "api", host="code.acme.io", org="platform", provider="gitlab"),
                 _repo(2, "api", host="code.acme.io", org="acme/scm/platform", provider="gitlab")]
        plan = tr.plan_repos([{"url": "https://code.acme.io/acme/scm/platform/api", "_line": 2}], repos, "monitored")
        assert _ids(plan["todo"]) == [2]

    def test_bitbucket_server_still_canonicalized(self):
        repos = [_repo(1, "repo", host="bb.acme.io", org="proj", provider="bitbucket_server",
                       http_url="https://bb.acme.io/scm/proj/repo.git")]
        plan = tr.plan_repos([{"url": "https://bb.acme.io/projects/PROJ/repos/repo/browse", "_line": 2}], repos, "monitored")
        assert _ids(plan["todo"]) == [1]

    # 4. a provider id that contradicts the row's URL is a conflict
    def test_provider_id_contradicting_url_is_conflict(self):
        repos = [_repo(1, "a", provider_id="777"), _repo(2, "b", host="gitlab.com", integration_id=2)]
        plan = tr.plan_repos([{"provider_id": "777", "url": "https://gitlab.com/acme/b", "_line": 2}], repos, "monitored")
        assert plan["conflicts"] and not plan["todo"]
        assert "provider id 777" in plan["entries"][0]["reason"]

    def test_provider_id_agreeing_with_url_matches(self):
        repos = [_repo(1, "a", provider_id="777")]
        plan = tr.plan_repos([{"provider_id": "777", "url": "git@github.com:acme/a.git", "_line": 2}], repos, "monitored")
        assert _ids(plan["todo"]) == [1]


# ── No URL credentials in logs, summary or report ──

class TestReviewFixes4:
    TOKEN_URL = "https://bob:s3cr3t@git.acme.com/acme/a.git"

    def test_scope_write_error_redacted_in_log_summary_and_report(self, tmp_path, caplog):
        import logging
        api, scope = _api([_repo(1, "a", "monitored")]), MagicMock()
        scope.repository_ids.return_value = set()
        scope.add_repositories.side_effect = RuntimeError(f"HTTP 400 for {self.TOKEN_URL}")
        path, report = _write(tmp_path, "repo,team\nacme/a,BE\n"), tmp_path / "out.csv"
        with caplog.at_level(logging.INFO):
            summary = cmd_repos_from_csv(api, path, "assign", dry_run=False, teams_api=_teams("BE"),
                                         scope_api=scope, report=str(report))
        assert "s3cr3t" not in caplog.text and "s3cr3t" not in str(summary)
        assert "s3cr3t" not in report.read_text() and "git.acme.com/acme/a.git" in report.read_text()

    def test_team_list_and_scope_read_errors_redacted_in_summary(self, tmp_path):
        api, teams, scope = _api([_repo(1, "a", "monitored")]), _teams("BE"), MagicMock()
        scope.repository_ids.side_effect = RuntimeError(f"HTTP 500 {self.TOKEN_URL}")
        summary = cmd_repos_from_csv(api, _write(tmp_path, "repo,team\nacme/a,BE\n"), "assign", dry_run=False,
                                     teams_api=teams, scope_api=scope)
        assert summary["teams"]["errors"] and "s3cr3t" not in str(summary)
        teams.list.side_effect = RuntimeError(f"HTTP 503 {self.TOKEN_URL}")
        summary = cmd_repos_from_csv(api, _write(tmp_path, "repo,team\nacme/a,BE\n"), "assign", dry_run=False,
                                     teams_api=teams, scope_api=scope)
        assert summary["teams"]["errors"] and "s3cr3t" not in str(summary)

    def test_rejection_message_redacted_in_report_and_log(self, tmp_path, caplog):
        import logging
        api = MagicMock()
        api.list.return_value = [_repo(1, "a")]
        api.set_state.return_value = {"applied": [], "rejected": [
            {"id": 1, "code": "weird", "message": f"cannot clone {self.TOKEN_URL}"}]}
        report = tmp_path / "out.csv"
        with caplog.at_level(logging.INFO):
            cmd_repos_from_csv(api, _write(tmp_path, "repo\nacme/a\n"), "monitored", dry_run=False, report=str(report))
        assert "s3cr3t" not in report.read_text() and "s3cr3t" not in caplog.text
        assert "cannot clone" in report.read_text()

    def test_stop_error_redacted_in_summary(self, tmp_path):
        api = MagicMock()
        api.list.return_value = [_repo(1, "a")]
        # set_state catches the failed call and hands the exception back (see RepositoriesAPI.set_state)
        api.set_state.return_value = {"applied": [], "rejected": [], "failed": [1], "not_attempted": [],
                                      "error": RuntimeError(f"timeout talking to {self.TOKEN_URL}")}
        summary = cmd_repos_from_csv(api, _write(tmp_path, "repo\nacme/a\n"), "monitored", dry_run=False)
        assert summary["error"] and "s3cr3t" not in summary["error"]

    def test_report_writer_redacts_every_cell(self, tmp_path):
        e = {"line": 2, "input": "x", "matched_by": "url", "repo": {"id": 1, "http_url": self.TOKEN_URL},
             "state_before": "", "action": "monitored", "status": "error", "reason": f"boom {self.TOKEN_URL}",
             "teams": ["BE"], "team_results": {"BE": f"error — {self.TOKEN_URL}"}}
        path = tmp_path / "r.csv"
        tr.write_repo_report(str(path), {"entries": [e]})
        assert "s3cr3t" not in path.read_text() and "bob" not in path.read_text()


# ── preview_mapping placeholders ──────────────────────────────────────────────

class TestPreviewPlaceholders:

    def _run(self, monkeypatch, *argv):
        import sys
        import preview_mapping
        monkeypatch.setattr(sys, "argv", ["preview_mapping.py", "--token", "t", *argv])
        monkeypatch.setattr(preview_mapping, "load_config", lambda *_: {})
        monkeypatch.setattr(preview_mapping, "fetch", MagicMock(side_effect=SystemExit("fetched")))
        with pytest.raises(SystemExit) as ex:
            preview_mapping.main()
        return ex.value.code

    def test_real_names_starting_with_your_are_accepted(self, monkeypatch):
        assert self._run(monkeypatch, "--org", "your-company", "--project", "your-service") == "fetched"

    @pytest.mark.parametrize("argv", [("--org", "your-sonarcloud-org", "--project", "p"),
                                      ("--org", "acme", "--project", "your-org_your-repo")])
    def test_shipped_placeholders_are_rejected(self, monkeypatch, argv):
        assert self._run(monkeypatch, *argv) == 1


# ── Paging with a shifted list ──────────────────

class TestListPagingDuplicates:

    def _client(self, pages, total):
        client = MagicMock()
        client.get.side_effect = [{"items": [{"id": i} for i in p], "total": total} for p in pages] + \
                                 [{"items": [], "total": total}]
        return client

    def test_duplicate_does_not_end_paging_early(self):
        from linearb.repositories import RepositoriesAPI
        client = self._client([[1, 2], [2, 3], [4]], total=4)
        assert [r["id"] for r in RepositoriesAPI(client).list()] == [1, 2, 3, 4]
        assert client.get.call_count == 3

    def test_repo_removed_mid_read_stops_on_empty_page(self):
        from linearb.repositories import RepositoriesAPI
        client = self._client([[1, 2], [3]], total=4)
        assert [r["id"] for r in RepositoriesAPI(client).list()] == [1, 2, 3]
        assert client.get.call_count == 3
