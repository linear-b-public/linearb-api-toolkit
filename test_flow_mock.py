#!/usr/bin/env python3
"""
test_flow_mock.py — Smoke test for Flow migration using dummy data.

Runs the full extract → transform → dry-run pipeline without real credentials.
No Flow API calls. No LinearB API calls. Safe to run any time.

Usage:
  python test_flow_mock.py               # dry-run (default)
  python test_flow_mock.py --scenario cycle      # triggers cycle detection error
  python test_flow_mock.py --scenario deep       # triggers depth > 10 error
  python test_flow_mock.py --scenario hidden     # shows hidden team filtering

Fixture data lives in tests/fixtures/flow/ — edit those JSON files to change
the mock org structure without touching this script.
"""

import argparse
import json
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

# ── Load fixtures ─────────────────────────────────────────────────────────────
#
# Org structure (Acme):
#   Acme (root)
#   ├── Engineering
#   │   ├── Backend
#   │   └── Frontend
#   └── Revenue
#       └── Sales
#   └── Secret Ops  (hidden — filtered when skip_hidden=True)
#
# Plus one SSO-only user with no email (Eve).
#
# Fixture files: tests/fixtures/flow/{teams,users,memberships}.json
# These mirror real Flow API response envelopes: { count, next, previous, results[] }

_FIXTURE_DIR = Path(__file__).parent / "tests" / "fixtures" / "flow"


def _load_fixture(name: str) -> dict:
    """Load a Flow API fixture file and return the parsed JSON."""
    return json.loads((_FIXTURE_DIR / name).read_text())


def _fixture_results(name: str) -> list:
    """Return the results[] list from a fixture file."""
    return _load_fixture(name)["results"]


MOCK_TEAMS       = _fixture_results("teams.json")
MOCK_USERS       = _fixture_results("users.json")
MOCK_MEMBERSHIPS = _fixture_results("memberships.json")

# ── Edge-case scenarios ────────────────────────────────────────────────────────

CYCLE_TEAMS = [
    {"id": 1, "name": "TeamA", "parent": 2, "visibility": "SHOW"},
    {"id": 2, "name": "TeamB", "parent": 1, "visibility": "SHOW"},
]

DEEP_TEAMS = [
    {"id": i, "name": f"Level{i}", "parent": i - 1 if i > 1 else None, "visibility": "SHOW"}
    for i in range(1, 13)  # 12 levels — exceeds max of 10
]


def _build_mock_flow(teams, users, memberships):
    mock = MagicMock()
    mock.validate.return_value = None
    mock.get_teams.return_value = teams
    mock.get_users.return_value = users
    mock.get_memberships.return_value = memberships
    return mock


def _build_mock_lb():
    """Simulate an empty LinearB org (no existing teams or users)."""
    mock_client    = MagicMock()
    mock_teams_api = MagicMock()
    mock_users_api = MagicMock()

    mock_teams_api.client = mock_client
    mock_teams_api.list.return_value = []          # no existing teams
    mock_teams_api.find_by_name.return_value = None
    mock_users_api.list.return_value = []          # no existing users

    return mock_client, mock_teams_api, mock_users_api


def run_scenario(scenario: str):
    from flow_migrate import run_migration, DEFAULT_JOINED_AT
    from connectors.flow import FlowClient, FlowAuthError

    if scenario == "cycle":
        print("\n⚡  Scenario: CYCLE DETECTION\n" + "─" * 50)
        teams, users, memberships = CYCLE_TEAMS, [], []
    elif scenario == "deep":
        print("\n⚡  Scenario: HIERARCHY TOO DEEP (>10 levels)\n" + "─" * 50)
        teams, users, memberships = DEEP_TEAMS, [], []
    elif scenario == "hidden":
        print("\n⚡  Scenario: HIDDEN TEAM FILTERING (skip_hidden=True)\n" + "─" * 50)
        teams, users, memberships = MOCK_TEAMS, MOCK_USERS, MOCK_MEMBERSHIPS
    else:
        print("\n✅  Scenario: NORMAL DRY RUN\n" + "─" * 50)
        teams, users, memberships = MOCK_TEAMS, MOCK_USERS, MOCK_MEMBERSHIPS

    mock_flow = _build_mock_flow(teams, users, memberships)
    _, mock_teams_api, mock_users_api = _build_mock_lb()

    skip_hidden = scenario != "hidden"  # show hidden teams only in the 'hidden' scenario

    with patch("flow_migrate.FlowClient", return_value=mock_flow), \
         patch("flow_migrate.LinearBClient"), \
         patch("flow_migrate.TeamsAPI", return_value=mock_teams_api), \
         patch("flow_migrate.UsersAPI",  return_value=mock_users_api):
        try:
            run_migration(
                workspace        = "mock-workspace",
                flow_api_key     = "mock-flow-key",
                linearb_api_key  = "mock-lb-key",
                dry_run          = True,
                skip_hidden      = skip_hidden,
                output_path      = "/dev/null",
                joined_at        = DEFAULT_JOINED_AT,
            )
        except (ValueError, RuntimeError) as e:
            print(f"\n  ✗ Expected error caught: {e}\n")

    print()


def main():
    parser = argparse.ArgumentParser(description="Flow migration smoke test — no credentials needed")
    parser.add_argument(
        "--scenario",
        choices=["normal", "cycle", "deep", "hidden"],
        default="normal",
        help="Which scenario to run (default: normal)",
    )
    parser.add_argument(
        "--all", dest="run_all", action="store_true",
        help="Run all scenarios in sequence",
    )
    args = parser.parse_args()

    if args.run_all:
        for s in ["normal", "hidden", "cycle", "deep"]:
            run_scenario(s)
    else:
        run_scenario(args.scenario)


if __name__ == "__main__":
    main()
