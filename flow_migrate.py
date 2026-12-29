#!/usr/bin/env python3
"""
Flow → LinearB Migration Tool
──────────────────────────────
Pulls teams, users, and memberships from a Flow workspace and creates the
equivalent structure in LinearB.

Usage:
  python flow_migrate.py \\
      --workspace mycompany \\
      --flow-key  <FLOW_API_KEY> \\
      --linearb-key <LINEARB_API_KEY> \\
      [--dry-run] \\
      [--skip-hidden] \\
      [--output flow_migration_log.csv]

Environment variables (used instead of flags if set):
  FLOW_WORKSPACE, FLOW_API_KEY, LINEARB_API_KEY

"""

from __future__ import annotations

import argparse
import csv
import getpass
import logging
import os
import random
import sys
from collections import defaultdict, deque
from dataclasses import dataclass, field
from datetime import date, timedelta

from connectors.flow import FlowClient, FlowAuthError
from linearb.client import LinearBClient
from linearb.teams import TeamsAPI, RANDOM_COLORS
from linearb.users import UsersAPI

# ── Logging ───────────────────────────────────────────────────────────────────
from toolkit_logging import register_secret, setup_logging

setup_logging()
logger = logging.getLogger(__name__)

# ── Constants ─────────────────────────────────────────────────────────────────
MAX_HIERARCHY_DEPTH = 10          # LinearB supports up to 10 levels
DEFAULT_JOINED_AT   = str(date.today() - timedelta(days=365))  # today − 1 year
MIN_TEAM_NAME_LEN   = 3


# ── Result dataclasses ────────────────────────────────────────────────────────

@dataclass
class VerificationResult:
    """Outcome of _verify() — post-migration LinearB state check."""
    teams_ok: int = 0
    teams_missing: list = field(default_factory=list)   # team names not found post-load
    user_delta_ok: bool = True
    membership_discrepancies: list = field(default_factory=list)


@dataclass
class MigrationResult:
    """
    Returned by run_migration(). CLI callers may ignore it — backward compatible.
    Wizard reads it to build the migration report and display summaries.
    """
    existing_team_count: int = 0
    existing_user_count: int = 0
    teams_created: list = field(default_factory=list)   # names of teams created
    teams_skipped: list = field(default_factory=list)   # names already in LinearB
    users_created: list = field(default_factory=list)   # emails of users created
    failures: list = field(default_factory=list)         # (entity_type, name, reason)
    verification: VerificationResult | None = None


# ══════════════════════════════════════════════════════════════════════════════
# Transform helpers
# ══════════════════════════════════════════════════════════════════════════════

def _build_id_name_map(teams: list[dict]) -> dict[int, str]:
    """Map Flow team ID → team name."""
    return {t["id"]: t["name"] for t in teams}


def _detect_cycle(teams: list[dict]) -> list[int] | None:
    """
    Return the first cycle found in parent relationships, or None.
    Uses DFS colouring: 0=unvisited, 1=in-stack, 2=done.
    """
    parent_map: dict[int, int | None] = {
        t["id"]: t.get("parent") for t in teams
    }
    colour: dict[int, int] = {t["id"]: 0 for t in teams}
    path: list[int] = []

    def dfs(node: int) -> bool:
        colour[node] = 1
        path.append(node)
        parent = parent_map.get(node)
        if parent and parent in colour:
            if colour[parent] == 1:
                return True  # cycle detected
            if colour[parent] == 0:
                if dfs(parent):
                    return True
        colour[node] = 2
        path.pop()
        return False

    for team_id in list(colour):
        if colour[team_id] == 0:
            if dfs(team_id):
                return path[:]

    return None


def _validate_depth(teams: list[dict], id_name_map: dict[int, str]) -> None:
    """
    Raise ValueError if any team hierarchy exceeds MAX_HIERARCHY_DEPTH.
    """
    parent_map: dict[int, int | None] = {
        t["id"]: t.get("parent") for t in teams
    }

    def depth(tid: int, seen: set[int] = None) -> int:
        seen = seen or set()
        seen.add(tid)
        parent = parent_map.get(tid)
        if not parent or parent not in parent_map:
            return 1
        if parent in seen:
            return 1  # cycle — handled separately
        return 1 + depth(parent, seen)

    for team in teams:
        d = depth(team["id"])
        if d > MAX_HIERARCHY_DEPTH:
            raise ValueError(
                f"Team '{team['name']}' is at hierarchy depth {d}, "
                f"exceeding LinearB's maximum of {MAX_HIERARCHY_DEPTH}. "
                "Flatten or split the hierarchy before migrating."
            )


def _topological_sort(teams: list[dict]) -> list[list[dict]]:
    """
    Group teams by depth level (root first).
    Returns a list of levels: levels[0] = root teams, levels[1] = their children, etc.
    Each level must be fully created in LinearB before the next begins.
    """
    id_map: dict[int, dict] = {t["id"]: t for t in teams}
    level_map: dict[int, int] = {}

    def get_level(tid: int, visited: set[int]) -> int:
        if tid in level_map:
            return level_map[tid]
        if tid in visited:
            return 0  # cycle guard
        visited.add(tid)
        team = id_map.get(tid)
        if not team:
            return 0
        parent = team.get("parent")
        if not parent or parent not in id_map:
            level_map[tid] = 0
        else:
            level_map[tid] = 1 + get_level(parent, visited)
        return level_map[tid]

    for t in teams:
        get_level(t["id"], set())

    max_level = max(level_map.values(), default=0)
    levels: list[list[dict]] = [[] for _ in range(max_level + 1)]
    for t in teams:
        levels[level_map[t["id"]]].append(t)
    return levels


def _sanitise_name(name: str) -> str:
    """
    Ensure team name meets LinearB's minimum length requirement.
    Names shorter than MIN_TEAM_NAME_LEN are padded with underscores.
    """
    name = name.strip()
    if len(name) < MIN_TEAM_NAME_LEN:
        name = name.ljust(MIN_TEAM_NAME_LEN, "_")
        logger.warning(f"  ⚠ Team name too short — padded to '{name}'")
    return name


def _make_initials(name: str) -> str:
    """Generate up to 2-char initials from a team name."""
    words = name.split()
    if len(words) >= 2:
        return (words[0][0] + words[1][0]).upper()
    return name[:2].upper()


# ══════════════════════════════════════════════════════════════════════════════
# Core migration logic
# ══════════════════════════════════════════════════════════════════════════════

def _extract(flow: FlowClient) -> tuple[list, list, list]:
    """Step 1 — Pull everything from Flow."""
    logger.info("\n── Step 1: Extracting from Flow ──────────────────────────────")
    teams       = flow.get_teams()
    users       = flow.get_users()
    memberships = flow.get_memberships()
    return teams, users, memberships


def _transform(
    teams: list[dict],
    users: list[dict],
    memberships: list[dict],
    skip_hidden: bool,
) -> tuple[list[list[dict]], list[dict], dict[str, list[str]], list[dict]]:
    """
    Step 2 — Validate, filter, and reshape data for LinearB.

    Returns:
        levels          list of level-lists for top-down team creation
        lb_users        list of user dicts ready for LinearB
        members_by_team dict of team_name → [email, ...]
        log_rows        rows to write to the audit CSV
    """
    logger.info("\n── Step 2: Transforming ──────────────────────────────────────")

    # ── Cycle detection ───────────────────────────────────────────────────────
    cycle = _detect_cycle(teams)
    if cycle:
        id_name = _build_id_name_map(teams)
        cycle_names = " → ".join(id_name.get(i, str(i)) for i in cycle)
        raise ValueError(
            f"Circular team hierarchy detected: {cycle_names}. "
            "Fix in Flow before migrating."
        )

    # ── Filter hidden teams ───────────────────────────────────────────────────
    skipped_hidden: list[str] = []
    if skip_hidden:
        visible = []
        for t in teams:
            if t.get("visibility", "SHOW") == "HIDE":
                skipped_hidden.append(t["name"])
            else:
                visible.append(t)
        if skipped_hidden:
            logger.info(
                f"  ⚠ Skipping {len(skipped_hidden)} hidden team(s): "
                + ", ".join(skipped_hidden[:5])
                + ("…" if len(skipped_hidden) > 5 else "")
            )
        teams = visible

    # ── ID → name map ─────────────────────────────────────────────────────────
    id_name = _build_id_name_map(teams)
    valid_ids = set(id_name)

    # ── Depth validation ──────────────────────────────────────────────────────
    _validate_depth(teams, id_name)

    # ── Topological sort ──────────────────────────────────────────────────────
    levels = _topological_sort(teams)

    # ── Convert teams → LinearB format ───────────────────────────────────────
    for level in levels:
        for t in level:
            t["_lb_name"]     = _sanitise_name(t["name"])
            t["_lb_initials"] = _make_initials(t["_lb_name"])
            t["_lb_color"]    = random.choice(RANDOM_COLORS)
            parent_id = t.get("parent")
            t["_lb_parent"] = id_name.get(parent_id) if parent_id and parent_id in valid_ids else None

    # ── Users: filter out no-email accounts ──────────────────────────────────
    lb_users: list[dict] = []
    skipped_no_email = 0
    for u in users:
        if not u.get("email"):
            skipped_no_email += 1
            continue
        lb_users.append({"name": u["name"], "email": u["email"]})

    if skipped_no_email:
        logger.info(f"  ⚠ Skipped {skipped_no_email} Flow user(s) with no email address")

    # ── Memberships: group by team name ──────────────────────────────────────
    members_by_team: dict[str, list[str]] = defaultdict(list)
    log_rows: list[dict] = []
    valid_team_names = {t["name"] for level in levels for t in level}

    for m in memberships:
        team_name = m.get("team", {}).get("name", "")
        user_email = (m.get("apex_user") or {}).get("email", "")
        membership_type = m.get("membership_type", "")

        if team_name not in valid_team_names:
            continue  # team was hidden/filtered out
        if not user_email:
            continue  # no email → can't add to LinearB

        members_by_team[team_name].append(user_email)
        log_rows.append(
            {
                "team_name":       team_name,
                "user_email":      user_email,
                "membership_type": membership_type,
                "note":            "membership_type not imported to LinearB",
            }
        )

    logger.info(
        f"  ✓ Transform complete: "
        f"{sum(len(l) for l in levels)} teams across {len(levels)} level(s), "
        f"{len(lb_users)} users, "
        f"{sum(len(v) for v in members_by_team.values())} memberships"
    )

    return levels, lb_users, dict(members_by_team), log_rows


def _print_dry_run(
    levels: list[list[dict]],
    lb_users: list[dict],
    members_by_team: dict[str, list[str]],
    existing_teams: set[str],
    existing_users: set[str],
    skipped_hidden_count: int,
) -> None:
    """Step 3 — Print a human-readable dry-run summary."""
    total_teams      = sum(len(l) for l in levels)
    new_teams        = sum(1 for l in levels for t in l if t["_lb_name"].lower() not in existing_teams)
    new_users        = sum(1 for u in lb_users if u["email"].lower() not in existing_users)
    total_membership = sum(len(v) for v in members_by_team.values())

    print("\n" + "─" * 60)
    print("  DRY RUN — no changes will be made")
    print("─" * 60)
    print(f"  Teams to create    : {new_teams:>5}  (of {total_teams} total; {total_teams - new_teams} already exist)")
    print(f"  Users to create    : {new_users:>5}  (of {len(lb_users)} total; {len(lb_users) - new_users} already exist)")
    print(f"  Memberships to set : {total_membership:>5}")
    if skipped_hidden_count:
        print(f"\n  ⚠  Skipped (hidden in Flow) : {skipped_hidden_count} team(s)")
    print("\n  Hierarchy levels (created top-down):")
    for i, level in enumerate(levels):
        print(f"    Level {i}: {len(level)} team(s) — " + ", ".join(t["_lb_name"] for t in level[:4]) + ("…" if len(level) > 4 else ""))
    print("─" * 60)


def _load(
    levels: list[list[dict]],
    lb_users: list[dict],
    members_by_team: dict[str, list[str]],
    teams_api: TeamsAPI,
    users_api: UsersAPI,
    existing_teams: dict[str, dict],
    existing_users: set[str],
    joined_at: str,
    progress_callback=None,
) -> list[tuple[str, str, str]]:
    """
    Step 4 — Create teams, users, and memberships in LinearB.

    Returns a list of (entity_type, entity_name, reason) failure tuples.
    An empty list means everything succeeded.

    progress_callback: optional callable(message: str) for structured progress
    output. Default None = no-op. CLI callers omit it; wizard passes a lambda.
    """
    def _progress(msg: str) -> None:
        if progress_callback:
            progress_callback(msg)

    logger.info("\n── Step 4: Loading into LinearB ──────────────────────────────")
    failures: list[tuple[str, str, str]] = []

    # ── Create teams level-by-level ──────────────────────────────────────────
    created_teams: dict[str, dict] = dict(existing_teams)  # name→LB team object
    total_levels = len(levels)

    for i, level in enumerate(levels):
        _progress(f"  Creating level {i + 1}/{total_levels} teams…")
        to_create = []
        for t in level:
            lb_name = t["_lb_name"]
            if lb_name.lower() in {k.lower() for k in created_teams}:
                logger.info(f"  → Team '{lb_name}' already exists — skipping create")
                # Patch parent if it was created without one
                existing = next(
                    (v for k, v in created_teams.items() if k.lower() == lb_name.lower()),
                    None,
                )
                if existing and t["_lb_parent"]:
                    # GET /api/v2/teams returns the parent as a numeric
                    # "parent_id", not "parent_team" — check both so an
                    # already-correct parent (fetched live via find_by_name()
                    # below) isn't re-patched.
                    has_parent = bool(existing.get("parent_id")) or bool(existing.get("parent_team"))
                    if not has_parent:
                        logger.info(f"  → Patching parent for '{lb_name}' → '{t['_lb_parent']}'")
                        try:
                            teams_api.update(existing["id"], parent_team=t["_lb_parent"])
                        except Exception as e:
                            failures.append(("team", lb_name, f"patch parent failed: {e}"))
                continue

            payload: dict = {
                "name":     lb_name,
                "initials": t["_lb_initials"],
                "color":    t["_lb_color"],
            }
            if t["_lb_parent"]:
                payload["parent_team"] = t["_lb_parent"]
            to_create.append(payload)

        if to_create:
            logger.info(f"  Creating {len(to_create)} team(s) at level {i}…")
            try:
                teams_api.create_and_wait(to_create)
            except Exception as e:
                for payload in to_create:
                    failures.append(("team", payload["name"], f"create failed: {e}"))
                continue
            # Refresh cache for this level
            for payload in to_create:
                team_obj = teams_api.find_by_name(payload["name"])
                if team_obj:
                    created_teams[payload["name"]] = team_obj
        _progress(f"  ✓ Level {i + 1}/{total_levels} done")

    # ── Create users ──────────────────────────────────────────────────────────
    to_create_users = [
        u for u in lb_users if u["email"].lower() not in existing_users
    ]
    if to_create_users:
        logger.info(f"  Creating {len(to_create_users)} user(s)…")
        _progress(f"  Creating {len(to_create_users)} user(s)…")
        try:
            users_api.create_and_wait(
                [{"name": u["name"], "email": u["email"],
                  "permission": {"role": "viewer"}} for u in to_create_users]
            )
            _progress(f"  ✓ {len(to_create_users)} user(s) created")
        except Exception as e:
            for u in to_create_users:
                failures.append(("user", u["email"], f"create failed: {e}"))
    else:
        logger.info("  All users already exist in LinearB — skipping create")

    # ── Add members to teams ──────────────────────────────────────────────────
    total_teams_with_members = len(members_by_team)
    for idx, (team_name, emails) in enumerate(members_by_team.items(), 1):
        if idx % 5 == 0 or idx == total_teams_with_members:
            _progress(f"  Adding memberships: team {idx}/{total_teams_with_members}…")
        team_obj = teams_api.find_by_name(team_name)
        if not team_obj:
            logger.warning(f"  ⚠ Could not find team '{team_name}' in LinearB — skipping memberships")
            failures.append(("membership", team_name, "team not found in LinearB after load"))
            continue
        try:
            teams_api.add_members(
                team_obj["id"],
                emails=[{"email": email, "joined_at": joined_at} for email in emails],
            )
            logger.info(f"  ✓ Added {len(emails)} member(s) to '{team_name}'")
        except Exception as e:
            failures.append(("membership", team_name, f"add_members failed: {e}"))

    logger.info("\n  ✓ Migration complete")
    return failures


def _write_log(log_rows: list[dict], output_path: str) -> None:
    """Write the audit/log CSV."""
    if not log_rows:
        return
    with open(output_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(
            f, fieldnames=["team_name", "user_email", "membership_type", "note"]
        )
        writer.writeheader()
        writer.writerows(log_rows)
    logger.info(f"  📄 Audit log written to: {output_path}")


def _verify(
    teams_api: TeamsAPI,
    expected_team_names: set[str],
    pre_user_count: int,
    post_user_count: int,
) -> VerificationResult:
    """
    Post-migration verification — re-queries LinearB and checks expected state.

    Uses a single teams_api.list() paginate + client-side name-set diff.
    Never calls find_by_name() per team (would cause 429s on large orgs).
    Does not raise — returns a result with discrepancies so the caller can warn.
    """
    logger.info("\n── Verification ──────────────────────────────────────────────")
    result = VerificationResult()

    try:
        actual_names = {t["name"] for t in teams_api.list()}
        for name in expected_team_names:
            if name in actual_names:
                result.teams_ok += 1
            else:
                result.teams_missing.append(name)

        # User delta: new count should be >= pre-migration count
        created_delta = post_user_count - pre_user_count
        result.user_delta_ok = created_delta >= 0

        if result.teams_missing:
            logger.warning(
                f"  ⚠ Verification: {len(result.teams_missing)} team(s) not found "
                f"in LinearB after load: {', '.join(result.teams_missing[:5])}"
                + ("…" if len(result.teams_missing) > 5 else "")
            )
        else:
            logger.info(
                f"  ✓ Verification: {result.teams_ok}/{len(expected_team_names)} teams confirmed, "
                f"user delta +{created_delta}"
            )
    except Exception as e:
        logger.warning(f"  ⚠ Verification step failed: {e}")

    return result


# ══════════════════════════════════════════════════════════════════════════════
# Public entrypoint (called by wizard and CLI)
# ══════════════════════════════════════════════════════════════════════════════

def run_migration(
    workspace: str,
    flow_api_key: str,
    linearb_api_key: str,
    dry_run: bool = True,
    skip_hidden: bool = True,
    output_path: str = "flow_migration_log.csv",
    joined_at: str = DEFAULT_JOINED_AT,
    progress_callback=None,
) -> MigrationResult:
    """
    End-to-end Flow → LinearB migration.

    Always runs the transform and prints a dry-run summary.
    If dry_run=False, loads data into LinearB.

    Returns a MigrationResult with counts and any failures.
    CLI callers may ignore the return value — fully backward compatible.

    progress_callback: optional callable(msg: str) forwarded to _load().
    """
    result = MigrationResult()

    # ── Clients ───────────────────────────────────────────────────────────────
    flow = FlowClient(workspace=workspace, api_key=flow_api_key)
    flow.validate()

    client     = LinearBClient(api_key=linearb_api_key)
    teams_api  = TeamsAPI(client)
    users_api  = UsersAPI(client)

    # ── Extract ───────────────────────────────────────────────────────────────
    raw_teams, raw_users, raw_memberships = _extract(flow)

    # ── Transform ─────────────────────────────────────────────────────────────
    skipped_hidden_count = sum(
        1 for t in raw_teams if skip_hidden and t.get("visibility") == "HIDE"
    )
    levels, lb_users, members_by_team, log_rows = _transform(
        raw_teams, raw_users, raw_memberships, skip_hidden
    )

    # ── Pre-fetch existing LinearB state ─────────────────────────────────────
    logger.info("\n── Pre-fetching existing LinearB state ───────────────────────")
    existing_teams: dict[str, dict] = {
        t["name"]: t for t in teams_api.list()
    }
    existing_users: set[str] = {
        u["email"].lower()
        for u in users_api.list()
        if u.get("email")
    }
    logger.info(
        f"  Found {len(existing_teams)} existing team(s) and "
        f"{len(existing_users)} existing user(s) in LinearB"
    )

    result.existing_team_count = len(existing_teams)
    result.existing_user_count = len(existing_users)

    # ── Compute planned creates/skips (used by dry-run and MigrationResult) ──
    existing_lower = {k.lower() for k in existing_teams}
    result.teams_created = [
        t["_lb_name"] for lvl in levels for t in lvl
        if t["_lb_name"].lower() not in existing_lower
    ]
    result.teams_skipped = [
        t["_lb_name"] for lvl in levels for t in lvl
        if t["_lb_name"].lower() in existing_lower
    ]
    result.users_created = [
        u["email"] for u in lb_users
        if u["email"].lower() not in existing_users
    ]

    # ── Dry-run summary ───────────────────────────────────────────────────────
    _print_dry_run(
        levels, lb_users, members_by_team,
        existing_lower,
        existing_users,
        skipped_hidden_count,
    )

    if dry_run:
        logger.info("  Dry-run complete. Re-run without --dry-run to apply.")
        return result

    # ── Load ──────────────────────────────────────────────────────────────────
    failures = _load(
        levels, lb_users, members_by_team,
        teams_api, users_api,
        existing_teams, existing_users,
        joined_at,
        progress_callback=progress_callback,
    )
    result.failures = failures

    # Reconcile teams_created: remove teams whose create actually failed so the
    # migration report doesn't misreport failed creates as successes.
    failed_team_creates = {
        name for (etype, name, reason) in failures
        if etype == "team" and "create failed" in reason
    }
    if failed_team_creates:
        result.teams_created = [t for t in result.teams_created if t not in failed_team_creates]

    # ── Verification ──────────────────────────────────────────────────────────
    expected_names = {t["_lb_name"] for lvl in levels for t in lvl}
    # Cheap single-page call to get total — consistent with the pre-migration snapshot approach.
    post_users_data = client.get("/api/v1/users", params={"page_size": 1, "offset": 0})
    post_users = post_users_data.get("total", result.existing_user_count)
    result.verification = _verify(
        teams_api,
        expected_team_names=expected_names,
        pre_user_count=result.existing_user_count,
        post_user_count=post_users,
    )

    # ── Write audit log ───────────────────────────────────────────────────────
    _write_log(log_rows, output_path)

    return result


# ══════════════════════════════════════════════════════════════════════════════
# CLI
# ══════════════════════════════════════════════════════════════════════════════

def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Migrate teams, users, and memberships from Flow to LinearB."
    )
    p.add_argument("--workspace",    default=os.environ.get("FLOW_WORKSPACE"),
                   help="Flow workspace subdomain (e.g. 'mycompany')")
    p.add_argument("--flow-key",     default=os.environ.get("FLOW_API_KEY"),
                   help="Flow API key (or set FLOW_API_KEY env var)")
    p.add_argument("--linearb-key",  default=os.environ.get("LINEARB_API_KEY"),
                   help="LinearB API key (or set LINEARB_API_KEY env var)")
    p.add_argument("--dry-run",      action="store_true",
                   help="Preview only — no changes made to LinearB")
    p.add_argument("--skip-hidden",  action="store_true", default=True,
                   help="Skip teams with visibility=HIDE (default: true)")
    p.add_argument("--include-hidden", dest="skip_hidden", action="store_false",
                   help="Include hidden teams")
    p.add_argument("--output",       default="flow_migration_log.csv",
                   help="Path for the audit CSV (default: flow_migration_log.csv)")
    p.add_argument("--joined-at",    default=DEFAULT_JOINED_AT,
                   help=f"Membership joined_at date YYYY-MM-DD (default: {DEFAULT_JOINED_AT})")
    return p


def main() -> None:
    parser = _build_parser()
    args   = parser.parse_args()

    # ── Resolve credentials (prompt if missing) ───────────────────────────────
    workspace = args.workspace
    if not workspace:
        workspace = input("  Flow workspace (subdomain, e.g. 'mycompany'): ").strip()
        if not workspace:
            print("  ✗ Workspace cannot be empty.")
            sys.exit(1)

    flow_key = args.flow_key
    if not flow_key:
        flow_key = getpass.getpass("  Flow API key (input hidden): ").strip()
        if not flow_key:
            print("  ✗ Flow API key cannot be empty.")
            sys.exit(1)

    lb_key = args.linearb_key
    if not lb_key:
        lb_key = getpass.getpass("  LinearB API key (input hidden): ").strip()
        if not lb_key:
            print("  ✗ LinearB API key cannot be empty.")
            sys.exit(1)

    register_secret(flow_key)
    register_secret(lb_key)

    try:
        run_migration(
            workspace      = workspace,
            flow_api_key   = flow_key,
            linearb_api_key= lb_key,
            dry_run        = args.dry_run,
            skip_hidden    = args.skip_hidden,
            output_path    = args.output,
            joined_at      = args.joined_at,
        )
    except FlowAuthError as e:
        print(f"\n  ✗ {e}")
        sys.exit(1)
    except ValueError as e:
        print(f"\n  ✗ Validation error: {e}")
        sys.exit(1)
    except KeyboardInterrupt:
        print("\n  Cancelled.")
        sys.exit(0)


if __name__ == "__main__":
    main()
