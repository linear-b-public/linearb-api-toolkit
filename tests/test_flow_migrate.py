"""
tests/test_flow_migrate.py
━━━━━━━━━━━━━━━━━━━━━━━━━
Tests for flow_migrate.py — transform helpers, validators, and orchestration.

Key invariants:
  - Cycle detection raises before any API call.
  - Depth > 10 raises ValueError.
  - Topological sort produces root-first level groups.
  - Hidden teams are filtered before transformation when skip_hidden=True.
  - Users with no email are silently dropped.
  - Dry-run skips all LinearB API calls.
  - run_migration() returns MigrationResult.
  - _load() returns failures list.
  - _verify() diffs LinearB state against expected names.
  - FlowClient.get_counts() uses _get() not _paginate().
"""

import pytest
from unittest.mock import MagicMock, patch, call

from flow_migrate import (
    _detect_cycle,
    _validate_depth,
    _topological_sort,
    _build_id_name_map,
    _sanitise_name,
    _make_initials,
    _transform,
    _verify,
    run_migration,
    MigrationResult,
    VerificationResult,
)


# ── Fixtures: sample Flow data ─────────────────────────────────────────────────

def make_team(id, name, parent=None, visibility="SHOW"):
    return {"id": id, "name": name, "parent": parent, "visibility": visibility}


def make_user(id, name, email=None):
    return {"id": id, "name": name, "email": email}


def make_membership(team_name, user_email, membership_type="contributor"):
    return {
        "team":            {"id": 1, "name": team_name},
        "apex_user":       {"id": 1, "name": "User", "email": user_email},
        "membership_type": membership_type,
    }


# ── _detect_cycle ──────────────────────────────────────────────────────────────

def test_detect_cycle_no_cycle():
    teams = [
        make_team(1, "Company"),
        make_team(2, "Engineering", parent=1),
        make_team(3, "Backend", parent=2),
    ]
    assert _detect_cycle(teams) is None


def test_detect_cycle_direct():
    """A → B → A."""
    teams = [
        make_team(1, "A", parent=2),
        make_team(2, "B", parent=1),
    ]
    result = _detect_cycle(teams)
    assert result is not None
    assert len(result) >= 2


def test_detect_cycle_self():
    """Team that is its own parent."""
    teams = [make_team(1, "Self", parent=1)]
    assert _detect_cycle(teams) is not None


def test_detect_cycle_three_node():
    """A → B → C → A."""
    teams = [
        make_team(1, "A", parent=3),
        make_team(2, "B", parent=1),
        make_team(3, "C", parent=2),
    ]
    assert _detect_cycle(teams) is not None


# ── _validate_depth ────────────────────────────────────────────────────────────

def make_chain(depth: int) -> list[dict]:
    """Create a linear chain of `depth` teams."""
    return [make_team(i, f"Team{i}", parent=i - 1 if i > 1 else None) for i in range(1, depth + 1)]


def test_validate_depth_ok():
    teams = make_chain(10)
    id_name = _build_id_name_map(teams)
    _validate_depth(teams, id_name)  # should not raise


def test_validate_depth_too_deep():
    teams = make_chain(11)
    id_name = _build_id_name_map(teams)
    with pytest.raises(ValueError, match="depth 11"):
        _validate_depth(teams, id_name)


# ── _topological_sort ──────────────────────────────────────────────────────────

def test_topological_sort_root_first():
    teams = [
        make_team(1, "Company"),
        make_team(2, "Engineering", parent=1),
        make_team(3, "Backend", parent=2),
    ]
    levels = _topological_sort(teams)
    assert len(levels) == 3
    assert levels[0][0]["name"] == "Company"
    assert levels[1][0]["name"] == "Engineering"
    assert levels[2][0]["name"] == "Backend"


def test_topological_sort_multiple_roots():
    teams = [
        make_team(1, "OrgA"),
        make_team(2, "OrgB"),
        make_team(3, "TeamA", parent=1),
    ]
    levels = _topological_sort(teams)
    # Level 0 has 2 roots
    assert len(levels[0]) == 2
    root_names = {t["name"] for t in levels[0]}
    assert root_names == {"OrgA", "OrgB"}


def test_topological_sort_single():
    teams = [make_team(1, "Solo")]
    levels = _topological_sort(teams)
    assert levels == [[make_team(1, "Solo")]]


# ── _sanitise_name / _make_initials ───────────────────────────────────────────

def test_sanitise_name_normal():
    assert _sanitise_name("Backend") == "Backend"


def test_sanitise_name_short_padded():
    assert _sanitise_name("AB") == "AB_"


def test_sanitise_name_strips_whitespace():
    assert _sanitise_name("  QA  ") == "QA_"  # 2-char → padded


def test_make_initials_two_words():
    assert _make_initials("Backend Engineering") == "BE"


def test_make_initials_one_word():
    assert _make_initials("Platform") == "PL"


# ── _transform ─────────────────────────────────────────────────────────────────

SAMPLE_TEAMS = [
    make_team(1, "Company"),
    make_team(2, "Engineering", parent=1),
]

SAMPLE_USERS = [
    make_user(1, "Alice Smith", "alice@company.com"),
    make_user(2, "No Email User", email=None),   # should be filtered
]

SAMPLE_MEMBERSHIPS = [
    make_membership("Engineering", "alice@company.com"),
    make_membership("Engineering", None),  # no email → should be dropped
]


def test_transform_produces_levels():
    levels, lb_users, members_by_team, _ = _transform(
        SAMPLE_TEAMS, SAMPLE_USERS, SAMPLE_MEMBERSHIPS, skip_hidden=False
    )
    assert len(levels) == 2
    assert levels[0][0]["name"] == "Company"
    assert levels[1][0]["name"] == "Engineering"


def test_transform_drops_no_email_users():
    _, lb_users, _, _ = _transform(
        SAMPLE_TEAMS, SAMPLE_USERS, SAMPLE_MEMBERSHIPS, skip_hidden=False
    )
    emails = [u["email"] for u in lb_users]
    assert "alice@company.com" in emails
    assert None not in emails


def test_transform_skip_hidden():
    teams = [
        make_team(1, "Visible"),
        make_team(2, "Hidden", visibility="HIDE"),
    ]
    levels, _, _, _ = _transform(teams, [], [], skip_hidden=True)
    all_names = [t["name"] for level in levels for t in level]
    assert "Visible" in all_names
    assert "Hidden" not in all_names


def test_transform_include_hidden():
    teams = [
        make_team(1, "Visible"),
        make_team(2, "Hidden", visibility="HIDE"),
    ]
    levels, _, _, _ = _transform(teams, [], [], skip_hidden=False)
    all_names = [t["name"] for level in levels for t in level]
    assert "Visible" in all_names
    assert "Hidden" in all_names


def test_transform_members_by_team():
    _, _, members_by_team, _ = _transform(
        SAMPLE_TEAMS, SAMPLE_USERS, SAMPLE_MEMBERSHIPS, skip_hidden=False
    )
    assert "Engineering" in members_by_team
    assert "alice@company.com" in members_by_team["Engineering"]


def test_transform_cycle_raises():
    teams = [
        make_team(1, "A", parent=2),
        make_team(2, "B", parent=1),
    ]
    with pytest.raises(ValueError, match="[Cc]ircular"):
        _transform(teams, [], [], skip_hidden=False)


def test_transform_adds_lb_fields():
    levels, _, _, _ = _transform(SAMPLE_TEAMS, [], [], skip_hidden=False)
    company = levels[0][0]
    assert "_lb_name" in company
    assert "_lb_initials" in company
    assert "_lb_color" in company
    assert company["_lb_parent"] is None

    eng = levels[1][0]
    assert eng["_lb_parent"] == "Company"


# ── run_migration (dry-run, no real API calls) ────────────────────────────────

def _mock_flow_client(teams=None, users=None, memberships=None):
    """Return a FlowClient mock that returns controlled data."""
    mock = MagicMock()
    mock.validate.return_value = None
    mock.get_teams.return_value = teams or SAMPLE_TEAMS
    mock.get_users.return_value = users or [make_user(1, "Alice", "alice@co.com")]
    mock.get_memberships.return_value = memberships or []
    return mock


def _mock_teams_api(existing=None):
    mock = MagicMock()
    mock.list.return_value = iter(existing or [])
    mock.find_by_name.return_value = None
    return mock


def _mock_users_api(existing_emails=None):
    mock = MagicMock()
    mock.list.return_value = iter(
        [{"email": e} for e in (existing_emails or [])]
    )
    return mock


@patch("flow_migrate.UsersAPI")
@patch("flow_migrate.TeamsAPI")
@patch("flow_migrate.LinearBClient")
@patch("flow_migrate.FlowClient")
def test_dry_run_makes_no_lb_api_calls(
    MockFlowClient, MockLinearBClient, MockTeamsAPI, MockUsersAPI
):
    MockFlowClient.return_value = _mock_flow_client()
    mock_teams = _mock_teams_api()
    mock_users = _mock_users_api()
    MockTeamsAPI.return_value = mock_teams
    MockUsersAPI.return_value = mock_users

    run_migration(
        workspace        = "test",
        flow_api_key     = "flow-key",
        linearb_api_key  = "lb-key",
        dry_run          = True,
        skip_hidden      = True,
    )

    # In dry-run, create_and_wait and add_members must never be called
    mock_teams.create_and_wait.assert_not_called()
    mock_users.create_and_wait.assert_not_called()
    mock_teams.add_members.assert_not_called()


@patch("flow_migrate.UsersAPI")
@patch("flow_migrate.TeamsAPI")
@patch("flow_migrate.LinearBClient")
@patch("flow_migrate.FlowClient")
def test_live_run_calls_create(
    MockFlowClient, MockLinearBClient, MockTeamsAPI, MockUsersAPI
):
    MockFlowClient.return_value = _mock_flow_client()
    mock_teams = _mock_teams_api()
    mock_users = _mock_users_api()
    MockTeamsAPI.return_value = mock_teams
    MockUsersAPI.return_value = mock_users

    run_migration(
        workspace        = "test",
        flow_api_key     = "flow-key",
        linearb_api_key  = "lb-key",
        dry_run          = False,
        skip_hidden      = True,
        output_path      = "/dev/null",
    )

    mock_teams.create_and_wait.assert_called()


@patch("flow_migrate.UsersAPI")
@patch("flow_migrate.TeamsAPI")
@patch("flow_migrate.LinearBClient")
@patch("flow_migrate.FlowClient")
def test_existing_teams_not_recreated(
    MockFlowClient, MockLinearBClient, MockTeamsAPI, MockUsersAPI
):
    """Teams that already exist in LinearB are not passed to create_and_wait."""
    existing = [{"name": "Company", "id": 99, "parent_team": None}]
    MockFlowClient.return_value = _mock_flow_client()
    mock_teams = _mock_teams_api(existing=existing)
    mock_users = _mock_users_api()
    MockTeamsAPI.return_value = mock_teams
    MockUsersAPI.return_value = mock_users

    run_migration(
        workspace        = "test",
        flow_api_key     = "flow-key",
        linearb_api_key  = "lb-key",
        dry_run          = False,
        skip_hidden      = True,
        output_path      = "/dev/null",
    )

    # create_and_wait should be called for Engineering but NOT for Company
    calls = mock_teams.create_and_wait.call_args_list
    for call_args in calls:
        payloads = call_args[0][0]  # first positional arg is list of payloads
        for p in payloads:
            assert p["name"] != "Company", "Company already exists, should not be re-created"


# ── add_members argument shape ─────────────────────────────────────────────────
# These tests guard against the bug where emails was passed as list[str] and
# joined_at was passed as a separate kwarg — neither of which add_members accepts.

@patch("flow_migrate.UsersAPI")
@patch("flow_migrate.TeamsAPI")
@patch("flow_migrate.LinearBClient")
@patch("flow_migrate.FlowClient")
def test_add_members_receives_list_of_dicts(
    MockFlowClient, MockLinearBClient, MockTeamsAPI, MockUsersAPI
):
    """add_members must receive emails as list[dict] with 'email' and 'joined_at' keys."""
    memberships = [make_membership("Engineering", "alice@co.com")]
    MockFlowClient.return_value = _mock_flow_client(memberships=memberships)
    mock_teams = _mock_teams_api()
    mock_teams.find_by_name.return_value = {"id": 42, "name": "Engineering"}
    mock_users = _mock_users_api()
    MockTeamsAPI.return_value = mock_teams
    MockUsersAPI.return_value = mock_users

    joined = "2025-06-26"
    run_migration(
        workspace       = "test",
        flow_api_key    = "flow-key",
        linearb_api_key = "lb-key",
        dry_run         = False,
        skip_hidden     = True,
        output_path     = "/dev/null",
        joined_at       = joined,
    )

    mock_teams.add_members.assert_called_once()
    _, kwargs = mock_teams.add_members.call_args

    emails_arg = kwargs["emails"]

    # Must be list[dict], not list[str]
    assert isinstance(emails_arg, list)
    assert all(isinstance(e, dict) for e in emails_arg), \
        "emails must be list[dict] — got list[str] or other type"

    # Each dict must carry both keys
    assert all("email" in e for e in emails_arg), "each email dict must have 'email' key"
    assert all("joined_at" in e for e in emails_arg), "each email dict must have 'joined_at' key"

    # Values are correct
    assert emails_arg[0]["email"] == "alice@co.com"
    assert emails_arg[0]["joined_at"] == joined

    # joined_at must NOT be a separate top-level kwarg
    assert "joined_at" not in kwargs, \
        "joined_at must be embedded per-email dict, not passed as a separate kwarg to add_members"


@patch("flow_migrate.UsersAPI")
@patch("flow_migrate.TeamsAPI")
@patch("flow_migrate.LinearBClient")
@patch("flow_migrate.FlowClient")
def test_add_members_multiple_emails_all_get_joined_at(
    MockFlowClient, MockLinearBClient, MockTeamsAPI, MockUsersAPI
):
    """Every email in a team gets the same joined_at date embedded in its dict."""
    memberships = [
        make_membership("Engineering", "alice@co.com"),
        make_membership("Engineering", "bob@co.com"),
    ]
    MockFlowClient.return_value = _mock_flow_client(memberships=memberships)
    mock_teams = _mock_teams_api()
    mock_teams.find_by_name.return_value = {"id": 42, "name": "Engineering"}
    mock_users = _mock_users_api()
    MockTeamsAPI.return_value = mock_teams
    MockUsersAPI.return_value = mock_users

    joined = "2025-06-26"
    run_migration(
        workspace       = "test",
        flow_api_key    = "flow-key",
        linearb_api_key = "lb-key",
        dry_run         = False,
        skip_hidden     = True,
        output_path     = "/dev/null",
        joined_at       = joined,
    )

    _, kwargs = mock_teams.add_members.call_args
    emails_arg = kwargs["emails"]

    assert len(emails_arg) == 2
    emails = {e["email"] for e in emails_arg}
    assert emails == {"alice@co.com", "bob@co.com"}
    assert all(e["joined_at"] == joined for e in emails_arg), \
        "all members must carry the joined_at date"


@patch("flow_migrate.UsersAPI")
@patch("flow_migrate.TeamsAPI")
@patch("flow_migrate.LinearBClient")
@patch("flow_migrate.FlowClient")
def test_add_members_not_called_when_team_missing(
    MockFlowClient, MockLinearBClient, MockTeamsAPI, MockUsersAPI
):
    """If find_by_name returns None, add_members must be skipped entirely."""
    memberships = [make_membership("Engineering", "alice@co.com")]
    MockFlowClient.return_value = _mock_flow_client(memberships=memberships)
    mock_teams = _mock_teams_api()
    mock_teams.find_by_name.return_value = None  # team not found in LinearB
    mock_users = _mock_users_api()
    MockTeamsAPI.return_value = mock_teams
    MockUsersAPI.return_value = mock_users

    run_migration(
        workspace       = "test",
        flow_api_key    = "flow-key",
        linearb_api_key = "lb-key",
        dry_run         = False,
        skip_hidden     = True,
        output_path     = "/dev/null",
    )

    mock_teams.add_members.assert_not_called()


# ── MigrationResult return type ──────────────────────────────────────

@patch("flow_migrate.UsersAPI")
@patch("flow_migrate.TeamsAPI")
@patch("flow_migrate.LinearBClient")
@patch("flow_migrate.FlowClient")
def test_dry_run_returns_migration_result(
    MockFlowClient, MockLinearBClient, MockTeamsAPI, MockUsersAPI
):
    """run_migration() must return a MigrationResult even on dry-run."""
    MockFlowClient.return_value = _mock_flow_client()
    MockTeamsAPI.return_value   = _mock_teams_api()
    MockUsersAPI.return_value   = _mock_users_api()

    result = run_migration(
        workspace       = "test",
        flow_api_key    = "flow-key",
        linearb_api_key = "lb-key",
        dry_run         = True,
        skip_hidden     = True,
    )

    assert isinstance(result, MigrationResult), "dry-run must return MigrationResult"
    assert result.verification is None  # not run on dry-run


@patch("flow_migrate.UsersAPI")
@patch("flow_migrate.TeamsAPI")
@patch("flow_migrate.LinearBClient")
@patch("flow_migrate.FlowClient")
def test_live_run_returns_migration_result_with_verification(
    MockFlowClient, MockLinearBClient, MockTeamsAPI, MockUsersAPI
):
    """Live run returns MigrationResult with VerificationResult attached."""
    MockFlowClient.return_value = _mock_flow_client()
    mock_teams = _mock_teams_api()
    mock_teams.list.side_effect = [
        iter([]),                                                        # pre-fetch
        iter([{"name": "Company"}, {"name": "Engineering"}]),           # _verify()
    ]
    MockTeamsAPI.return_value = mock_teams
    MockUsersAPI.return_value = _mock_users_api()

    result = run_migration(
        workspace       = "test",
        flow_api_key    = "flow-key",
        linearb_api_key = "lb-key",
        dry_run         = False,
        skip_hidden     = True,
        output_path     = "/dev/null",
    )

    assert isinstance(result, MigrationResult)
    assert result.verification is not None
    assert isinstance(result.verification, VerificationResult)


@patch("flow_migrate.UsersAPI")
@patch("flow_migrate.TeamsAPI")
@patch("flow_migrate.LinearBClient")
@patch("flow_migrate.FlowClient")
def test_migration_result_tracks_created_and_skipped(
    MockFlowClient, MockLinearBClient, MockTeamsAPI, MockUsersAPI
):
    """teams_created and teams_skipped correctly split the team list."""
    existing = [{"name": "Company", "id": 99, "parent_team": None}]
    MockFlowClient.return_value = _mock_flow_client()
    mock_teams = _mock_teams_api(existing=existing)
    MockTeamsAPI.return_value = mock_teams
    MockUsersAPI.return_value = _mock_users_api()

    result = run_migration(
        workspace       = "test",
        flow_api_key    = "flow-key",
        linearb_api_key = "lb-key",
        dry_run         = True,
        skip_hidden     = True,
    )

    assert "Company" in result.teams_skipped
    assert "Company" not in result.teams_created
    assert "Engineering" in result.teams_created


@patch("flow_migrate.UsersAPI")
@patch("flow_migrate.TeamsAPI")
@patch("flow_migrate.LinearBClient")
@patch("flow_migrate.FlowClient")
def test_load_failures_surface_in_migration_result(
    MockFlowClient, MockLinearBClient, MockTeamsAPI, MockUsersAPI
):
    """When create_and_wait raises, the failure is captured in MigrationResult.failures."""
    MockFlowClient.return_value = _mock_flow_client()
    mock_teams = _mock_teams_api()
    mock_teams.create_and_wait.side_effect = RuntimeError("API error")
    MockTeamsAPI.return_value = mock_teams
    MockUsersAPI.return_value = _mock_users_api()

    result = run_migration(
        workspace       = "test",
        flow_api_key    = "flow-key",
        linearb_api_key = "lb-key",
        dry_run         = False,
        skip_hidden     = True,
        output_path     = "/dev/null",
    )

    assert len(result.failures) > 0
    assert any(f[0] == "team" for f in result.failures)


@patch("flow_migrate.UsersAPI")
@patch("flow_migrate.TeamsAPI")
@patch("flow_migrate.LinearBClient")
@patch("flow_migrate.FlowClient")
def test_membership_failure_captured(
    MockFlowClient, MockLinearBClient, MockTeamsAPI, MockUsersAPI
):
    """When add_members raises, the failure appears in MigrationResult.failures."""
    memberships = [make_membership("Engineering", "alice@co.com")]
    MockFlowClient.return_value = _mock_flow_client(memberships=memberships)
    mock_teams = _mock_teams_api()
    mock_teams.find_by_name.return_value = {"id": 42, "name": "Engineering"}
    mock_teams.add_members.side_effect = RuntimeError("rate limited")
    MockTeamsAPI.return_value = mock_teams
    MockUsersAPI.return_value = _mock_users_api()

    result = run_migration(
        workspace       = "test",
        flow_api_key    = "flow-key",
        linearb_api_key = "lb-key",
        dry_run         = False,
        skip_hidden     = True,
        output_path     = "/dev/null",
    )

    membership_failures = [f for f in result.failures if f[0] == "membership"]
    assert len(membership_failures) == 1
    assert "Engineering" in membership_failures[0][1]


# ── _verify() ────────────────────────────────────────────────────────

def _make_teams_api_for_verify(lb_team_names: list[str]) -> MagicMock:
    mock = MagicMock()
    mock.list.return_value = iter([{"name": n} for n in lb_team_names])
    return mock


def test_verify_all_teams_found():
    expected = {"Backend", "Frontend", "Engineering"}
    teams_api = _make_teams_api_for_verify(["Backend", "Frontend", "Engineering", "Sales"])
    result = _verify(teams_api, expected_team_names=expected,
                     pre_user_count=10, post_user_count=15)
    assert result.teams_ok == 3
    assert result.teams_missing == []
    assert result.user_delta_ok is True


def test_verify_missing_team_detected():
    expected = {"Backend", "Frontend", "Engineering"}
    teams_api = _make_teams_api_for_verify(["Backend", "Frontend"])
    result = _verify(teams_api, expected_team_names=expected,
                     pre_user_count=10, post_user_count=12)
    assert result.teams_ok == 2
    assert "Engineering" in result.teams_missing


def test_verify_negative_user_delta_flagged():
    expected = {"Backend"}
    teams_api = _make_teams_api_for_verify(["Backend"])
    result = _verify(teams_api, expected_team_names=expected,
                     pre_user_count=10, post_user_count=8)
    assert result.user_delta_ok is False


def test_verify_survives_api_error():
    """_verify() must not raise even if teams_api.list() throws."""
    mock = MagicMock()
    mock.list.side_effect = RuntimeError("timeout")
    result = _verify(mock, expected_team_names={"Backend"},
                     pre_user_count=5, post_user_count=5)
    assert isinstance(result, VerificationResult)


# ── FlowClient.get_counts() ──────────────────────────────────────────

def test_get_counts_uses_get_not_paginate():
    """get_counts() must call _get() directly, never _paginate()."""
    from connectors.flow import FlowClient

    client = FlowClient.__new__(FlowClient)
    client._base = "https://test.appfireflow.com/v3/customer/core"
    client._get = MagicMock(side_effect=[
        {"count": 42, "next": None, "results": []},
        {"count": 156, "next": None, "results": []},
    ])
    client._paginate = MagicMock(side_effect=AssertionError("_paginate must not be called"))

    team_count, user_count = client.get_counts()

    assert team_count == 42
    assert user_count == 156
    assert client._get.call_count == 2
    client._paginate.assert_not_called()


def test_get_counts_passes_limit_1():
    """get_counts() must pass limit=1 to each _get() call."""
    from connectors.flow import FlowClient

    client = FlowClient.__new__(FlowClient)
    client._base = "https://test.appfireflow.com/v3/customer/core"
    client._get = MagicMock(side_effect=[
        {"count": 7, "results": []},
        {"count": 6, "results": []},
    ])

    client.get_counts()

    for c in client._get.call_args_list:
        params = c[1].get("params", c[0][1] if len(c[0]) > 1 else {})
        assert params.get("limit") == 1, "get_counts() must use limit=1"


# ── progress_callback wiring ─────────────────────────────────────────

@patch("flow_migrate.UsersAPI")
@patch("flow_migrate.TeamsAPI")
@patch("flow_migrate.LinearBClient")
@patch("flow_migrate.FlowClient")
def test_progress_callback_called_during_load(
    MockFlowClient, MockLinearBClient, MockTeamsAPI, MockUsersAPI
):
    """progress_callback passed to run_migration() is invoked during _load()."""
    MockFlowClient.return_value = _mock_flow_client()
    MockTeamsAPI.return_value   = _mock_teams_api()
    MockUsersAPI.return_value   = _mock_users_api()

    calls = []
    run_migration(
        workspace        = "test",
        flow_api_key     = "flow-key",
        linearb_api_key  = "lb-key",
        dry_run          = False,
        skip_hidden      = True,
        output_path      = "/dev/null",
        progress_callback=lambda msg: calls.append(msg),
    )

    assert len(calls) > 0, "progress_callback must be called at least once during _load()"
