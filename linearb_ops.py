#!/usr/bin/env python3
"""
LinearB Operations CLI — direct LinearB API interactions
─────────────────────────────────────────────────────────
Complements run.py (which pushes external metrics INTO LinearB).
This script manages LinearB entities: teams, users, git repositories, services, deployments.

Usage — Teams
─────────────
  python linearb_ops.py teams list [--search NAME]
  python linearb_ops.py teams create --name "Backend" [--initials BE] [--color "#3B48B3"]
  python linearb_ops.py teams sync                     # bulk from config.yaml
  python linearb_ops.py teams sync --csv teams.csv     # full workflow: users + teams + memberships
  python linearb_ops.py teams delete --team-id 123
  python linearb_ops.py teams delete --csv remove_teams.csv   # bulk delete by name
  python linearb_ops.py teams members --team-id 123
  python linearb_ops.py teams members --team-id 123 --add-email dev@company.com
  python linearb_ops.py teams members --team-id 123 --remove dev@company.com
  python linearb_ops.py teams backdate --joined-at 2025-01-01 [--team-id 123 ...]

  python linearb_ops.py teams prune --domain acme.com [--team "Engineering"]

Usage — Users
─────────────
  python linearb_ops.py users delete --csv emails.csv  # delete users by email
  python linearb_ops.py users reconcile --csv people.csv [--create-missing] [--create-logins]
                                        [--set-primary] [--rename] [--unmerge-invalid]
  python linearb_ops.py users primary --list-sources
  python linearb_ops.py users primary --priority linearb git [--domain acme.com] [--team NAME]

Usage — Git repositories
────────────────────────
  python linearb_ops.py repos list [--state monitored|not_monitored|failing|discovered]
                                   [--integration-id 46264] [--output repos.csv]
  python linearb_ops.py repos integrations             # git integration ids
  python linearb_ops.py --dry-run repos monitor --csv repos.csv [--integration-id ID]
                                   [--skip-failing] [--limit N] [--report report.csv]
                                   [--pushed-since 90d] [--team NAME] [--no-teams]
  python linearb_ops.py --dry-run repos monitor --match "acme/*" --pushed-since 90d
  python linearb_ops.py repos unmonitor --csv repos.csv
  python linearb_ops.py repos apply --csv repos.csv    # per-row action column
  python linearb_ops.py repos assign --csv repos.csv [--team NAME]   # team git scope only
  python linearb_ops.py repos health [--stale-days 90] [--output health.csv]

Usage — Combined delete (CSV with both email and team/name columns)
────────────────────────────────────────────────────────────────────
  python linearb_ops.py delete --csv users_and_teams.csv

CSV formats
───────────
  teams sync  --csv   name,email,team  (one row per user-team assignment)
  teams delete --csv  name             (team names, one per row)
  users delete --csv  email            (emails, one per row)
  delete --csv        email,team       (combined: deletes both)

Shared flags
────────────
  --mode auto|local|ci   secret resolution (default: auto)
  --config PATH          config file (default: config.yaml) — one per customer org
  --dry-run              print what would happen; no API calls made

Execution modes — same as run.py
  auto   config.yaml + env var overlay (default)
  local  config.yaml only
  ci     env vars required for secrets
"""

from __future__ import annotations

from __future__ import annotations

import argparse
import csv
import json
import logging
import os
import random
import re
import sys
import time
import yaml
from collections import Counter
from datetime import date as _date, timedelta as _timedelta

def _default_joined_at() -> str:
    """Default membership join date: one year ago (LinearB toolkit convention)."""
    return (_date.today() - _timedelta(days=365)).isoformat()

from linearb.client import AmbiguousWriteError, JobPendingError, LinearBClient
from toolkit_config import (  # noqa: F401  (re-exported for callers/tests)
    _SECRET_ENV_MAP, _set_nested, add_config_argument, load_config, resolve_secrets,
)
from linearb.teams import TeamsAPI, RANDOM_COLORS
from linearb.users import UsersAPI
from linearb.identities import (
    clean_team_name, current_primary, describe_source, email_domain, has_linearb_login, identities,
    matches_source, norm_email, normalize_domains, pick_split_user,
    plan_primary_by_email, plan_primary_by_source, plan_removals, plan_unmerge, resolve_users,
    one_person, primary_email, source_counts, strip_invisible, unclear_unmerges, user_emails,
)
from linearb.repositories import RepositoriesAPI, SETTABLE_STATES as SETTABLE_REPO_STATES
from linearb.integrations import IntegrationsAPI
from linearb.git_scope import TeamGitScopeAPI
import toolkit_repos

from toolkit_logging import setup_logging

setup_logging()
logger = logging.getLogger(__name__)

# ── CSV helpers ───────────────────────────────────────────────────────────────

def read_csv(path: str) -> list[dict]:
    """
    Read a CSV into a list of dicts. Handles UTF-8 BOM (utf-8-sig) and strips
    invisible copy/paste noise (zero-width spaces, BOM, bidi marks — see
    identities.INVISIBLE_CHARS; ZWNJ/ZWJ are kept) from headers
    and values — they make emails unmatchable and team names fail with 400.
    """
    def clean(v):
        return strip_invisible(v) if isinstance(v, str) else v

    with open(path, newline="", encoding="utf-8-sig") as f:
        rows = [
            {clean(k): clean(v) for k, v in row.items()}
            for row in csv.DictReader(f)
        ]
    return [row for row in rows if any(v for k, v in row.items() if k is not None)]


# ── Teams: sync from CSV ──────────────────────────────────────────────────────
#
# Reference implementation: teamsv2.py
#
# Flow:
#   1. Read CSV → aggregate users (one user can appear in multiple rows for
#      multiple teams)
#   2. Check which users already exist in LinearB
#   3. Create missing users (async) → wait for job → sleep 10s → re-query IDs
#   4. Patch user names that have drifted from LinearB's record
#   5. Re-query user list with fresh IDs
#   6. Determine which teams are needed; create missing ones (async) → wait
#   7. Re-query teams list to get IDs for newly created teams
#   8. For each user: diff required teams vs current membership → add only missing
#   9. Final re-query + verification pass

def _load_csv_users(csv_path: str, default_joined_at: str = None) -> list[dict]:
    """
    Parse the teams CSV (name, email, team[, joined_at]) into a deduplicated user list.
    A user appearing in N rows (one per team) is collapsed into one entry
    with a 'teams' list and a 'joined_at' dict mapping team_name → date.

    joined_at priority:
      1. Per-row 'joined_at' column in the CSV
      2. default_joined_at argument (set by wizard prompt)
      3. Today's date
    """
    rows = read_csv(csv_path)
    fallback = default_joined_at or _default_joined_at()
    users: dict[str, dict] = {}
    casing: dict[str, str] = {}   # team names are case-insensitive: first casing wins
    for row in rows:
        email     = row.get("email",     "").strip()
        name      = row.get("name",      "").strip()
        # LinearB rejects invisible formatting chars in team names — clean here so
        # lookups use the same name that gets created (person names keep ZWNJ/ZWJ)
        team      = clean_team_name(row.get("team", "")).strip()
        joined_at = row.get("joined_at", "").strip() or fallback
        if not email:
            continue
        if team:
            team = casing.setdefault(team.lower(), team)
        if email not in users:
            users[email] = {"name": name, "email": email, "teams": [], "joined_at": {}}
        if team and team not in users[email]["teams"]:
            users[email]["teams"].append(team)
            users[email]["joined_at"][team] = joined_at
    return list(users.values())


def _log_skipped_no_email(skipped: list[dict]) -> None:
    """Log users skipped for having no email on any identity (GitHub contributor accounts)
    by count + ids only — never the raw record, which carries names and other identities' emails."""
    sample = ", ".join(str(u.get("id")) for u in skipped[:5])
    more = f" (+{len(skipped) - 5} more)" if len(skipped) > 5 else ""
    logger.info(f"  ℹ {len(skipped)} user(s) with no email skipped — ids: {sample}{more}")


def _match_userlist(userlist: list[dict], all_users, report: bool = True) -> None:
    """
    Match each CSV user to a LinearB user by primary email OR any merged
    identity's email, and set lb_id / lb_name / lb_teams / exists in place.

    exists=True with lb_id=None means the email is ambiguous on LinearB and
    needs fixing in the UI first (never auto-created, membership skipped):
      split   — several LinearB users carry the email (unless exactly one has it
                as primary, which is then used)
      invalid — one LinearB user carries several CSV emails whose CSV names
                differ (two people merged together). When the names agree (or
                are blank) it's one person under several addresses and every
                one of those rows is matched to that user.

    Logs only ids and CSV emails — never data from other API records.
    """
    all_users = list(all_users)
    if report:
        skipped = [u for u in all_users if not user_emails(u)]
        if skipped:
            _log_skipped_no_email(skipped)
        logger.info(f"  → {len(all_users) - len(skipped)} user(s) in LinearB")

    res = resolve_users(userlist, all_users)
    # A user matching several CSV emails is one person listed under several
    # addresses (correct merge → match every row to it) unless the CSV names differ.
    csv_names = {norm_email(u["email"]): u.get("name") for u in userlist}
    merged: dict[str, dict] = {}
    blocked: set[str] = set()
    for lb_user, emails in res.invalid:
        if one_person(emails, csv_names):
            merged.update({e: lb_user for e in emails})
            if report:
                logger.info(f"  ℹ LinearB user id {lb_user.get('id')} carries CSV emails {emails} "
                            f"(same person) — rows matched to it")
        else:
            blocked |= set(emails)
            if report:
                logger.warning(f"  ⚠ LinearB user id {lb_user.get('id')} matches several CSV emails "
                               f"{emails} with different names — split it with "
                               f"`users reconcile --unmerge-invalid`; these rows are skipped")

    for user in userlist:
        email = norm_email(user["email"])
        found = None
        if email in res.resolved:
            found = res.resolved[email][1]
        elif email in merged:
            found = merged[email]
        elif email in res.split:
            split_users = res.split[email][1]
            found = pick_split_user(email, split_users)
            if report:
                ids = sorted(u.get("id") for u in split_users)
                tail = (f"using id {found['id']} (primary email match)" if found
                        else "skipped until merged")
                logger.warning(f"  ⚠ {user['email']} is split across LinearB users {ids} — "
                               f"merge them in the LinearB UI; {tail}")
            if not found:
                blocked = blocked | {email}

        if found:
            user["lb_id"]    = found["id"]
            user["lb_name"]  = found.get("name", "")
            user["lb_teams"] = {t["name"] for t in found.get("team_membership") or []}
            user["exists"]   = True
        else:
            user["lb_id"]    = None
            user["lb_name"]  = None
            user["lb_teams"] = set()
            user["exists"]   = email in blocked


def _refresh_users(users_api: UsersAPI, userlist: list[dict]) -> None:
    """
    Bulk re-fetch all LinearB users and update the in-memory list with
    current IDs, names, and team memberships.
    Uses a single paginated list() call instead of one GET per user,
    avoiding 429 rate-limit errors on large orgs.
    """
    logger.info("  Refreshing user list from LinearB (bulk, waiting 10s for settle)...")
    time.sleep(10)
    _match_userlist(userlist, users_api.list(), report=False)


def _teams_by_name(teams) -> dict[str, dict]:
    """Teams keyed by lower-cased name. If the org already has several casings of
    one name, the first listed is used."""
    out: dict[str, dict] = {}
    for t in teams:
        out.setdefault(t["name"].lower(), t)
    return out


def cmd_teams_sync_csv(
    teams_api: TeamsAPI,
    users_api: UsersAPI,
    csv_path: str,
    dry_run: bool,
    default_joined_at: str = None,
) -> dict:
    """Returns {"failed": N}: CSV rows (person + team) skipped or not confirmed after a
    real run; 0 on a dry run."""
    logger.info(f"Loading users from {csv_path}")
    userlist = _load_csv_users(csv_path, default_joined_at=default_joined_at)
    logger.info(f"  {len(userlist)} unique users across "
                f"{len({t for u in userlist for t in u['teams']})} teams")

    # ── Step 1: Bulk-fetch all existing users (single paginated request) ─────────
    # Avoids one GET per user which causes 429 on large orgs.
    logger.info("Fetching all existing users from LinearB (bulk)...")
    _match_userlist(userlist, users_api.list())

    # ── Step 2: Create missing users ──────────────────────────────────────────
    to_create = [
        {"name": u["name"], "email": u["email"]}
        for u in userlist if not u["exists"]
    ]
    if to_create:
        logger.info(f"Creating {len(to_create)} new user(s):")
        for u in to_create:
            logger.info(f"  + {u['name']} <{u['email']}>")
        if not dry_run:
            # Batch in chunks of 10K to match API limits
            for i in range(0, len(to_create), 10000):
                chunk = to_create[i:i + 10000]
                logger.info(f"  Submitting batch {i // 10000 + 1} ({len(chunk)} user(s))...")
                users_api.create_and_wait(chunk)
            _refresh_users(users_api, userlist)
        else:
            logger.info("[DRY RUN] Skipped user creation and refresh")
    else:
        logger.info("All users already exist — no creation needed")

    # ── Step 3: Sync user names ────────────────────────────────────────────────
    # Several rows (emails) can match one LinearB user: the first named row decides
    to_rename, seen = [], set()
    for u in userlist:
        if not u["lb_id"] or not u["name"] or u["lb_id"] in seen:
            continue
        seen.add(u["lb_id"])
        if u["lb_name"] and u["name"] != u["lb_name"]:
            to_rename.append(u)
    for u in to_rename:
        logger.info(f"Updating name: '{u['lb_name']}' → '{u['name']}' ({u['email']})")
        if not dry_run:
            users_api.update(u["lb_id"], name=u["name"])

    if to_rename and not dry_run:
        _refresh_users(users_api, userlist)

    # ── Step 4: Create missing teams ──────────────────────────────────────────
    required_teams = {t for u in userlist for t in u["teams"]}
    existing_teams = _teams_by_name(teams_api.list())
    to_create_teams = [
        {"name": name, "color": random.choice(RANDOM_COLORS)}
        for name in required_teams
        if name.lower() not in existing_teams
    ]
    queued_names = {t["name"].lower() for t in to_create_teams}
    if to_create_teams:
        logger.info(f"Creating {len(to_create_teams)} new team(s):")
        for t in to_create_teams:
            logger.info(f"  + {t['name']} (color {t['color']})")
        if not dry_run:
            teams_api.create_and_wait(to_create_teams)
            # Re-fetch so we have IDs for the newly created teams
            existing_teams = _teams_by_name(teams_api.list())
        else:
            logger.info("[DRY RUN] Skipped team creation")
    else:
        logger.info("All teams already exist — no creation needed")

    # ── Step 5: Add missing memberships ───────────────────────────────────────
    logger.info("Syncing team memberships...")
    changes = 0
    added: set[tuple] = set()   # several rows (emails) can match one LinearB user
    skipped = 0
    failed_rows: set[tuple] = set()     # (email, team): one CSV row, counted once

    def _fail(user: dict, teams) -> None:
        failed_rows.update((user["email"].lower(), t.lower()) for t in (teams or [""]))

    for user in userlist:
        # A dry run hasn't created anything yet: preview memberships of users and
        # teams it would create instead of reporting them as missing.
        pending_user = dry_run and not user["lb_id"] and not user["exists"]
        if not user["lb_id"] and not pending_user:
            logger.warning(f"  ⚠ No LinearB ID for {user['email']} — skipping membership")
            skipped += 1
            _fail(user, user["teams"])
            continue
        who = user["lb_id"] or ("new", user["email"].lower())
        lb_teams = {t.lower() for t in user["lb_teams"]}
        for team_name in sorted(t for t in user["teams"] if t.lower() not in lb_teams):
            if (who, team_name.lower()) in added:
                continue
            added.add((who, team_name.lower()))
            team = existing_teams.get(team_name.lower())
            pending_team = dry_run and not team and team_name.lower() in queued_names
            if not team and not pending_team:
                logger.warning(f"  ⚠ Team '{team_name}' not found — skipping")
                skipped += 1
                _fail(user, [team_name])
                continue
            joined_at = user.get("joined_at", {}).get(team_name) or _default_joined_at()
            new = [w for w, p in (("new user", pending_user), ("new team", pending_team)) if p]
            note = f" [{', '.join(new)}]" if new else ""
            logger.info(f"  + {user['email']} → {team_name} (joined: {joined_at}){note}")
            if not dry_run:
                teams_api.add_members(
                    team["id"],
                    user_ids=[{"id": user["lb_id"], "joined_at": joined_at}],
                )
            changes += 1

    if skipped:
        logger.warning(f"  ⚠ {skipped} skipped — see above")
    elif changes == 0:
        logger.info("  All memberships already up to date")

    # ── Step 6: Verify ────────────────────────────────────────────────────────
    # Nothing written → nothing to verify; skip the 10s settle + bulk re-fetch.
    wrote = bool(to_create or to_rename or to_create_teams or changes)
    all_ok = True
    if dry_run:
        logger.info("[DRY RUN] Verification skipped")
    elif not wrote:
        logger.info("Nothing changed — verification skipped")
    else:
        logger.info("Verifying...")
        _refresh_users(users_api, userlist)
        for u in userlist:
            if not u["exists"]:
                logger.warning(f"  ✗ User not found after sync: {u['email']}")
                all_ok = False
                _fail(u, u["teams"])
                continue
            have = {t.lower() for t in u["lb_teams"]}
            missing = {t for t in u["teams"] if t.lower() not in have}
            if missing:
                logger.warning(f"  ✗ {u['email']} missing teams: {missing}")
                all_ok = False
                _fail(u, missing)
        if all_ok:
            logger.info("  ✓ All users and memberships verified")
        else:
            logger.warning("  ⚠ Some items failed verification — re-run to retry")
    return {"failed": 0 if dry_run else len(failed_rows)}


# ── Teams: hierarchical sync ──────────────────────────────────────────────────
#
# CSV format:  name, email, team, group1, group2, group3
#
# group1 = top of org hierarchy (no parent)
# group2 = child of group1
# group3 = child of group2
# team   = leaf level (child of deepest non-empty group column)
#
# Empty columns = unused level for that row.
# Users are assigned to the deepest non-empty column in their row.
# Users can be assigned to any level (a group OR a leaf team).
# Multiple rows for the same user = multiple team/group assignments.
#
# Creation order is strictly top-down (group1 first, then group2, ..., then team)
# because LinearB resolves parent_team by name — the parent must exist first.

DIRECT_SUFFIX = " (Direct)"
CONTAINER_NAME = "All Teams"   # the org's root team; top-level teams sit under it


class HierarchyInputError(ValueError):
    """Bad hierarchical-sync input (e.g. an unknown --level-cols column),
    raised before any API call. Kept distinct from ValueError so callers
    don't mistake runtime failures (JSONDecodeError subclasses ValueError)
    for a usage error."""


def _job_failures(job) -> int:
    """Items an async create job rejected: `summary.failed`, else the `errors` count.
    A job can end `completed` with rejections (see LinearBClient.wait_for_job)."""
    if not isinstance(job, dict):
        return 0
    failed = (job.get("summary") or {}).get("failed")
    return failed if isinstance(failed, int) else len(job.get("errors") or [])


def _resolve_level_cols(col_names: list[str], level_cols: list[str] | None) -> list[str]:
    """
    Hierarchy columns in the CSV, outermost first.

    With `level_cols` (e.g. ["org", "department", "team"]) each name is matched
    case-insensitively to a CSV header; an unknown name raises HierarchyInputError.
    Without it, `group1..N` (sorted by number) followed by `team` are detected.
    """
    by_lower = {c.lower(): c for c in col_names}
    if level_cols:
        missing = [c for c in level_cols if c.lower() not in by_lower]
        if missing:
            raise HierarchyInputError(
                f"Hierarchy column(s) not in CSV: {missing}. CSV columns: {col_names}"
            )
        return [by_lower[c.lower()] for c in level_cols]

    # Detect group columns case-insensitively (Group1, GROUP1, group1 all work)
    # Sort numerically by the trailing integer so Group2 always follows Group1
    group_cols = sorted(
        [c for c in col_names if re.match(r"^group\d+$", c, re.IGNORECASE)],
        key=lambda c: int(re.search(r"\d+$", c).group()),
    )
    team_col = by_lower.get("team")
    if group_cols:
        logger.info(f"  Detected group columns: {group_cols} (+ team)")
    return group_cols + ([team_col] if team_col else [])


def _levels_by_depth(parents: dict[str, str | None]) -> list[dict]:
    """
    Group {team: parent} into tree levels: levels[0] = roots, levels[1] = their
    children, ... Insertion order is kept within a level. Depth comes from the
    resolved tree, not the CSV column, so a parent is always on an earlier level
    than its child even when the same name sits in different columns on different rows.
    """
    depth: dict[str, int] = {}

    def _depth(name: str) -> int:
        if name not in depth:
            parent = parents.get(name)
            depth[name] = 0 if parent is None else _depth(parent) + 1
        return depth[name]

    levels: list[dict] = []
    for name, parent in parents.items():
        d = _depth(name)
        while len(levels) <= d:
            levels.append({})
        levels[d][name] = parent
    return levels


TEAM_NAME_MAX = 100   # TeamV2CreationModel.name: 2..100 characters


def _apply_direct_subteams(
    parents: dict[str, str | None],
    users: list[dict],
    existing_children: set[str] = frozenset(),
    existing_parent_of: dict[str, str | None] | None = None,
) -> dict[str, str | None]:
    """
    For each team that has sub-teams AND members assigned to it directly, add a
    '<Team> (Direct)' child and move those members there, so every person sits
    on a leaf team. Mutates the users' `teams` / `joined_at`; returns the new
    {team: parent} map (each Direct team right after its parent).

    existing_children  — lowercase names of LinearB teams that already have
                         sub-teams, so a partial CSV still routes members of
                         such a team to its Direct team.
    existing_parent_of — {lowercase team name: lowercase parent name or None}
                         for LinearB teams, to catch a generated name taken by
                         an unrelated team.

    Every generated name is checked before any user is changed. Raises
    HierarchyInputError if one is over the API's 100-character limit, or is
    already a team (in the CSV or LinearB) that isn't a child of the team it
    was generated for: adding it would create a cycle or put members on an
    unrelated team.
    """
    has_children = {p.lower() for p in parents.values() if p is not None} | set(existing_children)
    pending = sorted({t for u in users for t in u["teams"] if t.lower() in has_children})
    if not pending:
        return parents

    csv_key = {n.lower(): n for n in parents}
    existing_parent_of = existing_parent_of or {}
    target_of: dict[str, str] = {}      # team → its Direct team (canonical casing)
    problems: list[str] = []
    # A Direct team the CSV lists with sub-teams of its own needs a Direct
    # team too, so follow the chain until every member lands on a leaf.
    while pending:
        name = pending.pop(0)
        if name in target_of:
            continue
        direct = f"{name}{DIRECT_SUFFIX}"
        key = direct.lower()
        if len(direct) > TEAM_NAME_MAX:
            problems.append(f"'{direct}' is longer than {TEAM_NAME_MAX} characters")
            continue
        if key in csv_key:
            csv_parent = parents[csv_key[key]]
            if (csv_parent or "").lower() != name.lower():
                problems.append(f"'{csv_key[key]}' is already in the CSV under "
                                f"'{csv_parent or 'top level'}', not '{name}'")
                continue
            direct = csv_key[key]                     # already listed under its team
        # Checked whatever the CSV says: with --in-place a team that lives under
        # another parent in LinearB would stay there and get these members.
        if key in existing_parent_of and existing_parent_of[key] != name.lower():
            problems.append(f"'{direct}' already exists in LinearB under another parent, "
                            f"not '{name}'")
            continue
        target_of[name] = direct
        if key in has_children:
            pending.append(direct)
    if problems:
        raise HierarchyInputError(
            "--direct can't create these sub-teams: " + "; ".join(problems)
            + ". Rename the teams in the CSV or run without --direct."
        )

    out: dict[str, str | None] = {}

    def place(name: str, parent: str | None) -> None:
        out.setdefault(name, parent)                  # its parent may have inserted it already
        direct = target_of.get(name)
        if direct and direct not in out:
            out[direct] = name
            logger.info(f"  + direct sub-team: '{direct}' (members of '{name}' who aren't on a sub-team)")
            place(direct, name)                       # a Direct team can need its own

    for name, parent in parents.items():
        place(name, parent)

    def leaf(team: str) -> str:
        while team in target_of:
            team = target_of[team]
        return team

    for u in users:
        new_teams, new_joined = [], {}
        for t in u["teams"]:
            target = leaf(t)
            if target not in new_teams:
                new_teams.append(target)
                new_joined[target] = u["joined_at"].get(t)
        u["teams"], u["joined_at"] = new_teams, new_joined
    return out


def _parse_hierarchical_csv(
    csv_path: str,
    default_joined_at: str = None,
    level_cols: list[str] | None = None,
    direct: bool = False,
) -> tuple[list[dict], list[dict]]:
    """
    Parse a hierarchical teams CSV and return (levels, users).

    levels — ordered list of dicts, one per tree depth (roots first).
             Each dict maps {team_name: parent_name_or_None}.
             Preserves insertion order so creation stays top-down.

    users  — list of {name, email, teams: [team_name, ...]} where each team
             is the deepest non-empty level the user belongs to in that row.

    level_cols — hierarchy columns, outermost first (case-insensitive). Default:
                 group1..N then team.
    direct     — put members of non-leaf teams on a '<Team> (Direct)' sub-team.

    Team names are global in LinearB, so a name is one team wherever it appears
    (case-insensitive, first casing wins). A name seen under a different parent
    than its first occurrence is warned about and the first parent is kept. A
    name repeated in consecutive columns of one row counts as a single level.
    Raises HierarchyInputError if a `level_cols` column is missing from the CSV,
    if no hierarchy column is found, or if a `direct` sub-team name is invalid.
    """
    rows = read_csv(csv_path)
    if not rows:
        return [], []

    col_names = list(rows[0].keys())
    level_cols = _resolve_level_cols(col_names, level_cols)

    if not level_cols:
        raise HierarchyInputError(
            f"No hierarchy columns in CSV — need group1, group2, ... and/or 'team', "
            f"or name them with --level-cols. CSV columns: {col_names}"
        )

    # {canonical_name: parent_canonical_or_None}, in first-seen order. Keyed
    # case-insensitively via `canonical` — first occurrence's casing wins.
    parents: dict[str, str | None] = {}
    canonical: dict[str, str] = {}
    conflicts: dict[str, set] = {}
    users: dict[str, dict] = {}  # email → {name, email, teams:[], joined_at:{}}
    fallback_joined_at = default_joined_at or _default_joined_at()
    extra_key = next((c for c in col_names if c.lower() == "extra_emails"), None)
    # Person/date headers are matched case-insensitively too, so 'Email' isn't
    # read as an empty email (which would make every row team-only).
    def _col(want: str) -> str:
        return next((c for c in col_names if c.strip().lower() == want), want)
    email_key, name_key, joined_key = _col("email"), _col("name"), _col("joined_at")

    def extra_col_val(row):
        return (row.get(extra_key) or "") if extra_key else ""

    for row in rows:
        email     = (row.get(email_key)  or "").strip()
        name      = (row.get(name_key)   or "").strip()
        joined_at = (row.get(joined_key) or "").strip() or fallback_joined_at

        # Ordered chain of canonical team names for this row, outermost first
        chain: list[str] = []
        for col in level_cols:
            val = clean_team_name(row.get(col) or "").strip()   # see _load_csv_users
            if not val:
                continue
            team = canonical.setdefault(val.lower(), val)
            # Same name in consecutive columns (e.g. Portfolio = Team-of-Teams):
            # one level, otherwise the team would become its own parent.
            if chain and chain[-1] == team:
                continue
            chain.append(team)

        if not chain:
            continue

        for pos, team in enumerate(chain):
            parent = chain[pos - 1] if pos > 0 else None
            if team not in parents:
                parents[team] = parent
            elif parents[team] != parent:
                conflicts.setdefault(team, {parents[team]}).add(parent)

        # A row without an email only defines teams (e.g. an empty team from `teams export`)
        if not email:
            continue

        # User is assigned to the deepest non-empty level in this row
        assigned_team = chain[-1]

        if email not in users:
            users[email] = {"name": name, "email": email, "teams": [], "joined_at": {}, "extra_emails": []}
        # Optional extra_emails column: ';'-separated secondary addresses for the same person
        existing_extras = {e.lower() for e in users[email]["extra_emails"]}
        for extra in re.split(r"[;,]", extra_col_val(row)):
            extra = extra.strip()
            if extra and extra.lower() != email.lower() and extra.lower() not in existing_extras:
                users[email]["extra_emails"].append(extra)
                existing_extras.add(extra.lower())
        if assigned_team not in users[email]["teams"]:
            users[email]["teams"].append(assigned_team)
            users[email]["joined_at"][assigned_team] = joined_at

    for team, seen in sorted(conflicts.items()):
        listed = sorted(p or "(top level)" for p in seen)
        logger.warning(
            f"  ⚠ Team '{team}' appears under several parents {listed} — "
            f"keeping '{parents[team] or '(top level)'}' (first occurrence)"
        )

    # An alias must map to exactly one person: drop aliases that are another
    # user's primary email or that an earlier user in the CSV already claimed.
    primaries = {e.lower() for e in users}
    alias_owner: dict[str, str] = {}
    for email, u in users.items():
        kept = []
        for extra in u["extra_emails"]:
            key = extra.lower()
            if key in primaries:
                logger.warning(f"  ⚠ extra_emails: '{extra}' (on {email}) is another user's primary email — skipped")
            elif key in alias_owner:
                logger.warning(f"  ⚠ extra_emails: '{extra}' (on {email}) already listed for {alias_owner[key]} — skipped")
            else:
                alias_owner[key] = email
                kept.append(extra)
        u["extra_emails"] = kept

    userlist = list(users.values())
    if direct:
        parents = _apply_direct_subteams(parents, userlist)
    return _levels_by_depth(parents), userlist


def _top_level_parent(existing: dict, csv_names: set[str], by_id: dict) -> str | None:
    """
    Name of the team to PATCH as `parent_team` so a team the CSV puts at the
    top level ends up at the top, or None when it is already there / can't be moved.

    The public API can't clear a parent: `parent_team: null` is rejected with
    422 "At least one field must be provided", and "" fails validation (verified
    live). In LinearB top-level teams sit under a root container ('All Teams'),
    so "top level" means a direct child of the root of the team's current tree.
    Returns None when the team is already a root or a direct child of its root.
    Also returns None, with a warning, when there is no container to move to: the
    root is itself a CSV team, or it isn't the org's only parentless team (so it is
    a real top-level team, not 'All Teams').
    """
    parent = by_id.get(existing.get("parent_id"))
    if parent is None:
        return None
    root, seen = parent, {existing["id"]}
    while root.get("parent_id") in by_id and root["id"] not in seen:
        seen.add(root["id"])
        root = by_id[root["parent_id"]]
    if root["id"] == parent["id"] and root["name"].lower() not in csv_names:
        return None                     # already directly under the container
    roots = [t for t in by_id.values() if t.get("parent_id") not in by_id]
    if root["name"].lower() in csv_names or len(roots) != 1:
        logger.warning(
            f"  ⚠ '{existing['name']}' is top-level in the CSV but sits under "
            f"'{parent['name']}', and its tree has no container to move it to "
            f"(the API can't clear a parent) — left in place"
        )
        return None
    return root["name"]


def cmd_teams_sync_hierarchical_csv(
    teams_api: TeamsAPI,
    users_api: UsersAPI,
    csv_path: str,
    dry_run: bool,
    default_joined_at: str = None,
    level_cols: list[str] | None = None,
    direct: bool = False,
    in_place: bool = False,
    full_org: bool = False,
) -> dict:
    """
    Sync a full org hierarchy from CSV.

    Returns {"failed": N}: writes that failed but didn't stop the sync (teams or
    users the create job rejected, team re-parents, membership adds). Non-zero
    means the org was only partly brought in line.
    Raises HierarchyInputError on bad input, before any API call.

    level_cols — hierarchy columns, outermost first (default: group1..N, team)
    direct     — members of non-leaf teams go to a '<Team> (Direct)' sub-team
    in_place   — never re-parent existing teams (missing teams are still created)
    full_org   — the CSV is the whole org: teams in its top column are moved to the
                 top level. Off by default, so a partial CSV never pulls a
                 team out of parents the CSV doesn't cover. Other re-parents run either way.

    CSV columns: name, email, team, group1, group2, group3
    - group1 = top of hierarchy, group2 = child of group1, etc.
    - team   = leaf level
    - Empty columns skip that level for the row
    - Users assigned to their deepest non-empty column (group OR team)

    Algorithm:
      1. Parse CSV → levels + users
      2. Print hierarchy preview
      3. Create teams level by level (group1 first, each level waits before next)
      4. Create missing users and wait for settle
      5. Diff and add missing memberships
    """
    logger.info(f"Loading hierarchical CSV from {csv_path}")
    # --direct is applied after the teams fetch below: it needs LinearB's
    # existing sub-teams and names, and must fail before anything is written.
    levels, userlist = _parse_hierarchical_csv(
        csv_path, default_joined_at=default_joined_at, level_cols=level_cols,
    )

    if not levels or all(len(l) == 0 for l in levels):
        logger.warning("No hierarchy data found — nothing to do")
        return {"failed": 0}

    # ── Step 1: Pre-fetch all existing teams in one paginated request ─────────
    # This avoids making one GET per team (which triggers 429 for large orgs).
    # We rebuild this cache after every batch create so subsequent levels can
    # see teams created in the previous level.
    def _load_teams_cache():
        logger.info("  Fetching all existing teams (bulk)...")
        cache = {}
        for t in teams_api.list():
            cache[t["name"].lower()] = t
        logger.info(f"  → {len(cache)} team(s) in LinearB")
        return cache

    teams_cache = _load_teams_cache()

    def _build_id_to_name(cache):
        return {t["id"]: t["name"] for t in cache.values()}

    id_to_name = _build_id_to_name(teams_cache)

    if direct:
        existing_parent_of = {
            key: (id_to_name.get(t.get("parent_id")) or "").lower() or None
            for key, t in teams_cache.items()
        }
        existing_children = {p for p in existing_parent_of.values() if p}
        parents = {name: parent for level in levels for name, parent in level.items()}
        parents = _apply_direct_subteams(parents, userlist, existing_children, existing_parent_of)
        levels = _levels_by_depth(parents)

    total_teams = sum(len(l) for l in levels)
    logger.info(
        f"  {len(userlist)} user(s) across {total_teams} team(s)/group(s) "
        f"in {sum(1 for l in levels if l)} level(s)"
    )

    # ── Step 2: Preview hierarchy tree ───────────────────────────────────────
    logger.info("Hierarchy tree:")
    for level_idx, level in enumerate(levels):
        for team_name, parent in level.items():
            indent = "  " * level_idx
            suffix = f"  ← parent: {parent}" if parent else "  [top-level]"
            logger.info(f"    {indent}• {team_name}{suffix}")

    def _current_parent_name(existing):
        # GET /api/v2/teams returns the parent as a numeric "parent_id", not
        # "parent_team" (that field name is only accepted on create/update
        # payloads). Resolve it via the id->name map built from the same
        # teams_cache. Fall back to "parent_team" in case the API ever
        # returns it directly (dict or string), for forward-compatibility.
        raw_parent = existing.get("parent_team")
        if isinstance(raw_parent, dict):
            return raw_parent.get("name")
        if isinstance(raw_parent, str) and raw_parent:
            return raw_parent
        parent_id = existing.get("parent_id")
        if parent_id:
            return id_to_name.get(parent_id)
        return None

    # ── Step 3: Collect all teams to create/fix, then send in ONE request ────────
    # LinearB holds a per-org lease on teams-bulk-creation.job. Sending one POST
    # per level causes the second POST to contend for the lease while the first
    # job is still processing, resulting in JobsConflictError and the job staying
    # in "submitted" forever. Sending all new teams in a single request avoids
    # this — LinearB resolves parent_team references by name server-side.
    logger.info("Creating / verifying teams...")
    all_to_create = []        # collected across all levels, sent in one request
    all_to_update = []        # (team_id, team_name, parent_name) — PATCHed individually
    csv_names = {n.lower() for level in levels for n in level}
    by_id = {t["id"]: t for t in teams_cache.values()}
    queued_names: set[str] = set()  # lowercase — guards against cross-level duplicates

    for level_idx, level in enumerate(levels):
        if not level:
            continue

        for team_name, parent_name in level.items():
            existing = teams_cache.get(team_name.lower())
            if existing:
                current_parent = _current_parent_name(existing)
                wrong_parent = bool(parent_name) and (current_parent or "").lower() != parent_name.lower()
                root_parent = None if parent_name else _top_level_parent(existing, csv_names, by_id)
                to_root = root_parent is not None

                if to_root and not full_org and not in_place:
                    logger.info(
                        f"  — exists (level {level_idx + 1}): '{team_name}' left under "
                        f"'{current_parent}' — top of this CSV, which may not be the whole org "
                        f"(use --full-org to move it to the top level)"
                    )
                elif (wrong_parent or to_root) and in_place:
                    logger.info(
                        f"  — exists (level {level_idx + 1}): '{team_name}' under "
                        f"'{current_parent or 'none'}' — CSV says '{parent_name or 'top level'}', "
                        f"left in place (--in-place)"
                    )
                elif wrong_parent or to_root:
                    target = parent_name or root_parent
                    label = f"'{target}'" + ("" if parent_name else " (top level)")
                    logger.info(
                        f"  ~ fix parent (level {level_idx + 1}): "
                        f"'{team_name}' → {label} (was: '{current_parent or 'none'}')"
                    )
                    all_to_update.append((existing["id"], team_name, target))
                else:
                    parent_str = f" (parent: {current_parent})" if current_parent else " [top-level]"
                    logger.info(f"  — exists (level {level_idx + 1}): '{team_name}'{parent_str}")
            else:
                lower = team_name.lower()
                if lower in queued_names:
                    logger.info(f"  — already queued (level {level_idx + 1}): '{team_name}' (cross-level duplicate)")
                    continue
                queued_names.add(lower)
                payload = {"name": team_name, "color": random.choice(RANDOM_COLORS)}
                if parent_name:
                    payload["parent_team"] = parent_name
                all_to_create.append(payload)
                parent_str = f" (parent: {parent_name})" if parent_name else " [top-level]"
                logger.info(f"  + queue (level {level_idx + 1}): '{team_name}'{parent_str}")

    failed = 0
    if all_to_create:
        if dry_run:
            logger.info(f"  [DRY RUN] Would create {len(all_to_create)} team(s) in one request")
        else:
            logger.info(f"  Creating {len(all_to_create)} team(s) in one request...")
            job = teams_api.create_and_wait(all_to_create)
            rejected = _job_failures(job)
            if rejected:
                # wait_for_job already logged each rejected item and its reason
                failed += rejected
                logger.warning(f"  ⚠ {rejected} of {len(all_to_create)} team(s) rejected — see above")
            else:
                logger.info(f"  ✓ All teams created")
            # Refresh cache so membership assignment below can resolve IDs.
            # Keep id_to_name in sync too — _current_parent_name closes over
            # it, and a stale map would silently miss newly created teams.
            teams_cache = _load_teams_cache()
            id_to_name = _build_id_to_name(teams_cache)

    if all_to_update:
        if dry_run:
            logger.info(
                f"  [DRY RUN] Would patch parent_team for {len(all_to_update)} existing team(s)"
            )
        else:
            before_reparents = failed
            for team_id, team_name, parent_name in all_to_update:
                try:
                    teams_api.update(team_id, parent_team=parent_name)
                    logger.info(f"  ✓ Updated parent: '{team_name}' → '{parent_name}'")
                except Exception as e:          # one bad PATCH mustn't abort the sync
                    failed += 1
                    logger.error(f"  ✗ Could not re-parent '{team_name}' (id={team_id}): {e}")
            reparent_failed = failed - before_reparents
            if reparent_failed:
                logger.warning(f"  ⚠ {reparent_failed} re-parent(s) failed — see above; safe to re-run")
            # Later steps read the cache; refresh so it reflects the new parents
            teams_cache = _load_teams_cache()

    # ── Step 4: Pre-fetch all existing users in one paginated request ─────────
    # Matched by primary email OR any merged identity's email (see _match_userlist).
    logger.info("Checking users...")
    logger.info("  Fetching all existing users (bulk)...")
    _match_userlist(userlist, users_api.list())

    to_create_users = []
    for u in userlist:
        if u["exists"]:
            # The API only accepts extra_emails on create and doesn't return them on
            # read, so there's no safe way to merge aliases into an existing user.
            if u.get("extra_emails"):
                logger.warning(f"  ⚠ {u['email']} already exists — extra_emails not applied (only set on create)")
            continue
        payload = {"name": u["name"], "email": u["email"]}
        if u.get("extra_emails"):
            payload["custom_info"] = {"extra_emails": u["extra_emails"]}
        to_create_users.append(payload)
    if to_create_users:
        logger.info(f"Creating {len(to_create_users)} new user(s)...")
        if not dry_run:
            # Batch in chunks of 10K to match API limits
            for i in range(0, len(to_create_users), 10000):
                chunk = to_create_users[i:i + 10000]
                logger.info(f"  Submitting batch {i // 10000 + 1} ({len(chunk)} user(s))...")
                rejected = _job_failures(users_api.create_and_wait(chunk))
                if rejected:
                    failed += rejected
                    logger.warning(f"  ⚠ {rejected} of {len(chunk)} user(s) rejected — see above")
            logger.info("  Waiting 10s for LinearB to settle before re-querying users...")
            time.sleep(10)
            # Re-fetch all users in one bulk call (not per-user)
            logger.info("  Fetching all existing users (bulk)...")
            _match_userlist(userlist, users_api.list(), report=False)
        else:
            logger.info("[DRY RUN] Skipped user creation and refresh")
    else:
        logger.info("  All users already exist")

    # ── Step 5: Diff and add missing memberships ──────────────────────────────
    # Refresh teams cache once more so it has IDs for all newly created teams
    if not dry_run:
        teams_cache = _load_teams_cache()

    logger.info("Syncing memberships...")
    changes = 0
    added: set[tuple] = set()   # several rows (emails) can match one LinearB user
    for user in userlist:
        # A dry run hasn't created anything yet: preview memberships of users
        # and teams it would create instead of reporting them as missing.
        pending_user = dry_run and not user.get("lb_id") and not user.get("exists")
        if not user.get("lb_id") and not pending_user:
            logger.warning(f"  ⚠ No LinearB ID for {user['email']} — skipping")
            continue
        who = user["lb_id"] if user.get("lb_id") else ("new", user["email"].lower())
        lb_teams = {t.lower() for t in user["lb_teams"]}
        for team_name in user["teams"]:
            if team_name.lower() in lb_teams:
                continue  # already a member (team names are case-insensitive)
            if (who, team_name.lower()) in added:
                continue
            added.add((who, team_name.lower()))
            team = teams_cache.get(team_name.lower())
            pending_team = dry_run and not team and team_name.lower() in queued_names
            if not team and not pending_team:
                if dry_run:
                    logger.warning(f"  ⚠ Team/group '{team_name}' not found — skipping")
                else:
                    # It should exist by now (created above): the membership is lost
                    failed += 1
                    logger.error(f"  ✗ Team/group '{team_name}' not found — "
                                 f"{user['email']} not added")
                continue
            joined_at = user.get("joined_at", {}).get(team_name) or _default_joined_at()
            new = [w for w, p in (("new user", pending_user), ("new team", pending_team)) if p]
            note = f" [{', '.join(new)}]" if new else ""
            logger.info(f"  + {user['email']} → {team_name} (joined: {joined_at}){note}")
            changes += 1
            if dry_run:
                continue
            try:
                results = teams_api.add_members(
                    team["id"],
                    user_ids=[{"id": user["lb_id"], "joined_at": joined_at}],
                )
            except Exception as e:          # one bad add mustn't abort the sync
                failed += 1
                logger.error(f"  ✗ Could not add {user['email']} to '{team_name}': {e}")
                continue
            for r in results if isinstance(results, list) else []:
                if r.get("status") != "associated":
                    failed += 1
                    logger.error(f"  ✗ {user['email']} → '{team_name}': {r.get('status')}")

    if changes == 0:
        logger.info("  All memberships already up to date")

    if dry_run:
        logger.info("[DRY RUN] No changes made — re-run without --dry-run to apply")
    elif failed:
        logger.warning(f"⚠ Hierarchical sync finished with {failed} failure(s) — see above; safe to re-run")
    else:
        logger.info("✓ Hierarchical sync complete")
    return {"failed": failed}


# ── Teams: other commands ─────────────────────────────────────────────────────

def team_member_counts(users) -> Counter:
    """
    Members per team id, from each user's `team_membership`. GET /api/v2/teams
    returns an empty `contributors` even for teams with members, and one GET per
    team would hit the rate limit on large orgs; this is one bulk users fetch.
    """
    return Counter(tid for u in users
                   for tid in {m.get("id") for m in u.get("team_membership") or []})


def format_team_tree(teams: list[dict], counts: dict) -> list[str]:
    """
    Indented tree lines for a list of teams from GET /api/v2/teams, using each
    team's `parent_id`. A team whose parent isn't in the list is shown as a
    root. Children are sorted by name; each line shows id and member count
    (`counts`: team id → members, see team_member_counts).
    """
    by_id = {t["id"]: t for t in teams}
    children: dict = {}
    for t in teams:
        parent = t.get("parent_id") if t.get("parent_id") in by_id else None
        children.setdefault(parent, []).append(t)
    for kids in children.values():
        kids.sort(key=lambda t: t["name"].lower())

    lines: list[str] = []
    seen: set = set()

    def walk(team: dict, depth: int) -> None:
        if team["id"] in seen:          # defensive: a parent_id cycle can't recurse forever
            return
        seen.add(team["id"])
        n = counts.get(team["id"], 0)
        members = f"  ({n} member{'s' if n != 1 else ''})" if n else ""
        lines.append(f"{'    ' * depth}{team['name']}  [{team['id']}]{members}")
        for child in children.get(team["id"], []):
            walk(child, depth + 1)

    for root in children.get(None, []):
        walk(root, 0)
    for t in teams:                     # anything only reachable through a cycle
        if t["id"] not in seen:
            walk(t, 0)
    return lines


def cmd_teams_list(api: TeamsAPI, args, users_api: UsersAPI):
    teams = list(api.list(search_term=args.search))
    if not teams:
        logger.info("No teams found.")
        return
    counts = team_member_counts(users_api.list())
    if getattr(args, "tree", False):
        for line in format_team_tree(teams, counts):
            logger.info(f"  {line}")
        logger.info(f"\n  Total: {len(teams)} team(s)")
        return
    for t in teams:
        logger.info(
            f"  [{t['id']:>6}]  {t['name']:<30}  "
            f"initials={t.get('initials', '—'):<4}  "
            f"members={counts.get(t['id'], 0)}"
        )
    logger.info(f"\n  Total: {len(teams)} team(s)")


def build_team_export_rows(
    teams: list[dict], members_by_team: dict, users: list[dict]
) -> tuple[list[str], list[dict], dict]:
    """
    Rows for a `sync-hierarchy` CSV that recreates `teams` and their members.

    Columns: name, email, joined_at, group1..N, where group1..N is the team's path
    from the top level, so each person lands on their own team. A team with no
    exportable members gets one row with a blank email (creates the team only).
    The 'All Teams' container (the org's only parentless team, by that name) is
    left out: the target org has its own. When that's unclear (a single root with
    another name), the root is kept and exported as a team. Members with no email
    (auto-created git accounts) and deleted memberships are skipped and counted.

    An email must belong to one person in the file: sync-hierarchy matches by
    email, so two LinearB users exported under one address would become one
    person in the target org. Those users' memberships are skipped and their
    ids listed in stats["duplicate_email_users"].

    Returns (header, rows, stats).
    """
    by_id = {t["id"]: t for t in teams}
    roots = [t for t in teams if t.get("parent_id") not in by_id]
    container = (roots[0]["id"] if len(roots) == 1
                 and roots[0]["name"].strip().lower() == CONTAINER_NAME.lower() else None)
    user_by_id = {u.get("id"): u for u in users}
    stats = {"teams": 0, "memberships": 0, "no_email": 0, "deleted": 0, "container_members": 0,
             "duplicate_email": 0, "duplicate_email_users": [],
             "unclear_root": roots[0]["name"] if len(roots) == 1 and container is None else None}

    def path(team: dict) -> list[str]:
        names, cur, seen = [], team, set()
        while cur is not None and cur["id"] != container and cur["id"] not in seen:
            seen.add(cur["id"])
            names.append(cur["name"])
            cur = by_id.get(cur.get("parent_id"))
        return names[::-1]

    def email_of(uid, member: dict) -> str:
        # GET /members returns unified users with connected_users, like GET /users
        user = user_by_id.get(uid) or {}
        email = primary_email(user) or primary_email(member)
        return email or next(iter(sorted(user_emails(user) | user_emails(member))), "")

    # Emails claimed by more than one exported user
    owners: dict[str, set] = {}
    for tid, resp in members_by_team.items():
        if tid == container:
            continue
        for m in _members_list(resp):
            email = "" if m.get("deleted_at") else email_of(m.get("id"), m)
            if email:
                owners.setdefault(email.lower(), set()).add(m.get("id"))
    shared = {e for e, ids in owners.items() if len(ids) > 1}
    stats["duplicate_email_users"] = sorted(
        {uid for e in shared for uid in owners[e]}, key=str)

    rows: list[dict] = []
    for line_team in _tree_order(teams):
        members = _members_list(members_by_team.get(line_team["id"]))
        if line_team["id"] == container:
            stats["container_members"] = sum(1 for m in members if not m.get("deleted_at"))
            continue
        team_path = path(line_team)
        stats["teams"] += 1
        groups = {f"group{i}": n for i, n in enumerate(team_path, 1)}
        added = 0
        for m in members:
            if m.get("deleted_at"):
                stats["deleted"] += 1
                continue
            uid = m.get("id")
            email = email_of(uid, m)
            if not email:
                stats["no_email"] += 1
                continue
            if email.lower() in shared:
                stats["duplicate_email"] += 1
                continue
            name = (user_by_id.get(uid) or {}).get("name") or m.get("name") or ""
            rows.append({"name": name, "email": email,
                         "joined_at": (m.get("joined_at") or "")[:10], **groups})
            added += 1
        if not added:
            rows.append({"name": "", "email": "", "joined_at": "", **groups})
        stats["memberships"] += added

    depth = max((sum(1 for k in r if k.startswith("group")) for r in rows), default=0)
    header = ["name", "email", "joined_at"] + [f"group{i}" for i in range(1, depth + 1)]
    return header, rows, stats


def _tree_order(teams: list[dict]) -> list[dict]:
    """Teams parents-first, children sorted by name (same order as `format_team_tree`)."""
    by_id = {t["id"]: t for t in teams}
    children: dict = {}
    for t in teams:
        parent = t.get("parent_id") if t.get("parent_id") in by_id else None
        children.setdefault(parent, []).append(t)
    for kids in children.values():
        kids.sort(key=lambda t: t["name"].lower())
    out, seen = [], set()

    def walk(team):
        if team["id"] in seen:
            return
        seen.add(team["id"])
        out.append(team)
        for child in children.get(team["id"], []):
            walk(child)

    for root in children.get(None, []):
        walk(root)
    for t in teams:
        walk(t)
    return out


def cmd_teams_export(teams_api: TeamsAPI, users_api: UsersAPI, csv_path: str,
                     dry_run: bool = False) -> dict:
    """
    Write every team, its place in the hierarchy and its members (with join
    dates) to a CSV that `teams sync-hierarchy --full-org` can load into another
    org. Read-only: one GET per team for members, plus one bulk users fetch.
    dry_run reports what would be written and leaves csv_path untouched.
    """
    teams = list(teams_api.list())
    if teams:
        logger.info(f"Exporting {len(teams)} team(s)...")
        members_by_team = {}
        for i, t in enumerate(teams, 1):
            members_by_team[t["id"]] = teams_api.get_members(t["id"])
            if i % 25 == 0 and i < len(teams):
                logger.info(f"  fetched members for {i}/{len(teams)} teams...")
        users = list(users_api.list())
    else:
        members_by_team, users = {}, []
    header, rows, stats = build_team_export_rows(teams, members_by_team, users)

    # Always (over)write the file, so an empty export never leaves an older
    # export at this path looking like the current one.
    if not dry_run:
        with open(csv_path, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=header, restval="")
            writer.writeheader()
            writer.writerows(rows)

    if not stats["teams"]:
        logger.error("✗ No teams to export"
                     + ("" if dry_run else f" — {csv_path} has a header row only"))
        return stats

    if dry_run:
        logger.info(f"[DRY RUN] Would write {stats['teams']} team(s), {stats['memberships']} "
                    f"membership(s) to {csv_path} — file not touched")
    else:
        logger.info(f"✓ Wrote {stats['teams']} team(s), {stats['memberships']} membership(s) to {csv_path}")
    if stats["unclear_root"]:
        logger.warning(f"  ⚠ The org's top team '{stats['unclear_root']}' isn't named "
                       f"'{CONTAINER_NAME}', so it was exported as a team (group1). Remove that "
                       f"column's value before loading if it's only a container")
    if stats["duplicate_email"]:
        logger.warning(f"  ⚠ {stats['duplicate_email']} membership(s) skipped: LinearB users "
                       f"{stats['duplicate_email_users']} share an email, and would become one "
                       f"person in the target org. Merge or fix them in LinearB, then export again")
    if stats["container_members"]:
        logger.warning(f"  ⚠ {stats['container_members']} member(s) sit directly on the top-level "
                       f"container, which isn't exported — not included")
    if stats["no_email"]:
        logger.warning(f"  ⚠ {stats['no_email']} membership(s) skipped: the user has no email "
                       f"(e.g. auto-created git accounts) and can't be matched in another org")
    if stats["deleted"]:
        logger.info(f"  {stats['deleted']} deleted membership(s) skipped")
    logger.info(f"  Load into the target org with: teams sync-hierarchy --csv {csv_path} --full-org "
                f"(dry run first)")
    return stats


def cmd_teams_create(api: TeamsAPI, args, dry_run: bool):
    team = {"name": args.name}
    if args.initials:
        team["initials"] = args.initials
    if args.color:
        team["color"] = args.color
    if args.parent:
        team["parent_team"] = args.parent
    logger.info(f"Creating team: {json.dumps(team)}")
    if dry_run:
        logger.info("[DRY RUN] No API call made.")
        return
    result = api.create([team])
    logger.info(f"  Submitted — job_id: {result.get('job_id')}")


def cmd_teams_sync_config(api: TeamsAPI, cfg: dict, dry_run: bool):
    """Bulk-create teams from the 'teams:' section of config.yaml."""
    team_configs = cfg.get("teams", [])
    if not team_configs:
        logger.warning("No 'teams:' section in config.yaml — nothing to sync")
        return
    existing = {t["name"].lower(): t for t in api.list()}
    to_create = []
    for tc in team_configs:
        name = tc.get("name", "")
        if name.lower() in existing:
            logger.info(f"  — skip (exists): {name}")
        else:
            payload = {"name": name}
            for field in ("initials", "color", "parent_team"):
                if tc.get(field):
                    payload[field] = tc[field]
            to_create.append(payload)
            logger.info(f"  + queued: {name}")

    if to_create:
        if dry_run:
            logger.info(f"[DRY RUN] Would create: {[t['name'] for t in to_create]}")
        else:
            api.create_and_wait(to_create)
            existing = {t["name"].lower(): t for t in api.list()}

    for tc in team_configs:
        members = tc.get("members", [])
        if not members:
            continue
        team = existing.get(tc["name"].lower())
        if not team:
            logger.info(f"  ⚠ '{tc['name']}' not visible yet — re-run once job completes")
            continue
        emails = [
            {"email": m["email"], **({"joined_at": m["joined_at"]} if "joined_at" in m else {})}
            for m in members if "email" in m
        ]
        if dry_run:
            logger.info(f"  [DRY RUN] Would add {len(emails)} member(s) to '{tc['name']}'")
        else:
            api.add_members(team["id"], emails=emails)
            logger.info(f"  ✓ Added {len(emails)} member(s) to '{tc['name']}'")


def cmd_teams_delete_by_id(api: TeamsAPI, args, dry_run: bool):
    logger.info(f"Deleting team {args.team_id}")
    if dry_run:
        logger.info("[DRY RUN] No API call made.")
        return
    ok = api.delete(args.team_id)
    logger.info("  ✓ Deleted" if ok else "  ✗ Delete failed")


def is_undeletable_team(error: Exception) -> bool:
    """
    True if LinearB refused a team delete because the team is synced or already
    gone: a skip, not a failure. The reason is in the response body; an
    HTTPError's own text only has the status and URL.
    """
    text = f"{error} {getattr(getattr(error, 'response', None), 'text', '')}".lower()
    return "unsupported type" in text or "does not exist" in text


def cmd_teams_delete_by_csv(api: TeamsAPI, csv_path: str, dry_run: bool) -> dict:
    """
    Delete teams listed in a CSV.
    Expects a 'name' column (or falls back to 'team').
    Gracefully skips teams that cannot be deleted (e.g. synced/external teams).
    Returns {"failed": N}: deletes LinearB refused (not-found and synced teams
    are skips, not failures).
    """
    failed = 0
    rows = read_csv(csv_path)
    if not rows:
        logger.warning("CSV is empty — nothing to do")
        return {"failed": 0}
    col = "name" if "name" in rows[0] else "team"
    names = [r[col].strip() for r in rows if r.get(col, "").strip()]
    logger.info(f"Deleting {len(names)} team(s) from {csv_path}")
    for name in names:
        team = api.find_by_name(name)
        if not team:
            logger.warning(f"  ⚠ Not found: '{name}'")
            continue
        action = "WOULD DELETE" if dry_run else "Deleting"
        logger.info(f"  {action}: '{name}' (id={team['id']})")
        if dry_run:
            continue
        try:
            api.delete(team["id"])
            logger.info(f"  ✓ Deleted: '{name}'")
        except Exception as e:
            if is_undeletable_team(e):
                logger.warning(f"  ⚠ Skipped '{name}' — synced or unsupported team type")
            else:
                failed += 1
                logger.error(f"  ✗ Failed '{name}': {e}")
    if failed:
        logger.error(f"✗ {failed} delete(s) failed — see above")
    return {"failed": failed}


def cmd_teams_members(api: TeamsAPI, args, dry_run: bool):
    if args.add_email:
        if not args.joined_at:
            # Re-sending a member with a date changes their join date in place, so the
            # default date must never reach someone who is already on the team.
            email = norm_email(args.add_email)
            if any(not m.get("deleted_at") and (norm_email(m.get("email") or "") == email
                                                or email in user_emails(m))
                   for m in _members_list(api.get_members(args.team_id))):
                logger.info(f"{args.add_email} is already on team {args.team_id} — nothing to do "
                            f"(pass --joined-at to change the join date)")
                return
        entry = {"email": args.add_email, "joined_at": args.joined_at or _default_joined_at()}
        logger.info(f"Adding {args.add_email} to team {args.team_id} (joined: {entry['joined_at']})")
        if not dry_run:
            api.add_members(args.team_id, emails=[entry])
            logger.info("  ✓ Done")
        else:
            logger.info("[DRY RUN] No API call made.")
    elif args.remove:
        logger.info(f"Removing {args.remove} from team {args.team_id}")
        if not dry_run:
            api.remove_member(args.team_id, args.remove)
            logger.info("  ✓ Done")
        else:
            logger.info("[DRY RUN] No API call made.")
    else:
        data = api.get_members(args.team_id)
        contributors = data.get("contributors", []) if isinstance(data, dict) else data
        if not contributors:
            logger.info(f"  Team {args.team_id} has no members.")
            return
        for m in contributors:
            logger.info(f"  [{m.get('id', '?'):>8}]  {m.get('name', '—'):<30}  {m.get('provider_id', '')}")


# ── Teams: backdate membership joined_at ──────────────────────────────────────

BACKDATE_CHUNK_SIZE = 100   # proven per-call size for PATCH /members


def _members_list(resp) -> list[dict]:
    """GET /teams/{id}/members returns a plain list; tolerate wrapped shapes too."""
    if isinstance(resp, list):
        return resp
    if isinstance(resp, dict):
        for key in ("contributors", "items", "members", "data"):
            if isinstance(resp.get(key), list):
                return resp[key]
    return []


def cmd_teams_backdate(
    api: TeamsAPI,
    joined_at: str,
    dry_run: bool,
    team_ids: list[int] = None,
) -> dict:
    """
    Move every current team membership's joined_at back to `joined_at`.

    Uses PATCH /api/v2/teams/{id}/members, which updates an existing
    membership's date in place. Never uses POST /members (that replaces the
    whole member list).

    Only memberships whose current joined_at is *later* than the target are
    changed — anything already on or before the target date is left alone, so
    this never moves a date forward. Members with deleted_at set are skipped.

    Returns a summary dict:
      {teams, updated, already_ok, skipped_deleted, failed: [{team, id, status}]}
    """
    try:
        target = _date.fromisoformat(joined_at)
    except (TypeError, ValueError):
        raise ValueError(f"joined_at must be YYYY-MM-DD, got {joined_at!r}")
    joined_at = target.isoformat()

    if team_ids:
        wanted = set(team_ids)
        teams = [t for t in api.list() if t.get("id") in wanted]
        missing = wanted - {t["id"] for t in teams}
        for tid in sorted(missing):
            logger.warning(f"  ⚠ Team id {tid} not found — skipped")
    else:
        teams = list(api.list())

    summary = {"teams": 0, "updated": 0, "already_ok": 0, "skipped_deleted": 0, "failed": []}
    verb = "WOULD SET" if dry_run else "Setting"
    logger.info(f"Backdating memberships to {joined_at} across {len(teams)} team(s)"
                f"{' [DRY RUN]' if dry_run else ''}")

    for team in teams:
        tid, tname = team["id"], team.get("name", "?")
        members = _members_list(api.get_members(tid))
        to_change, already_ok, deleted = [], 0, 0
        for m in members:
            uid = m.get("id")
            if not isinstance(uid, int) or uid < 1:
                continue
            if m.get("deleted_at"):
                deleted += 1
                continue
            current = (m.get("joined_at") or "")[:10]
            try:
                if current and _date.fromisoformat(current) <= target:
                    already_ok += 1
                    continue
            except ValueError:
                pass   # unparseable current date → treat as needing the update
            to_change.append(uid)

        summary["teams"] += 1
        summary["already_ok"] += already_ok
        summary["skipped_deleted"] += deleted
        logger.info(f"  {tname} (id={tid}): {len(to_change)} to change, "
                    f"{already_ok} already on/before {joined_at}"
                    + (f", {deleted} deleted user(s) skipped" if deleted else ""))
        if not to_change:
            continue
        logger.info(f"    {verb} joined_at={joined_at} for {len(to_change)} member(s)")
        if dry_run:
            summary["updated"] += len(to_change)
            continue

        for i in range(0, len(to_change), BACKDATE_CHUNK_SIZE):
            chunk = to_change[i:i + BACKDATE_CHUNK_SIZE]
            try:
                results = api.add_members(
                    tid,
                    user_ids=[{"id": uid, "joined_at": joined_at} for uid in chunk],
                    idempotent=True,
                )
            except Exception as e:
                logger.error(f"    ✗ {tname}: chunk of {len(chunk)} failed: {e}")
                summary["failed"].extend({"team": tname, "id": uid, "status": "error"} for uid in chunk)
                continue
            ok = 0
            for r in results if isinstance(results, list) else []:
                if r.get("status") == "associated":
                    ok += 1
                else:
                    summary["failed"].append(
                        {"team": tname, "id": r.get("user_identifier"), "status": r.get("status")})
            summary["updated"] += ok
            logger.info(f"    ✓ {ok}/{len(chunk)} updated")

    label = "would be updated" if dry_run else "updated"
    logger.info(f"Done: {summary['updated']} membership(s) {label}, "
                f"{summary['already_ok']} already on/before {joined_at}, "
                f"{summary['skipped_deleted']} deleted skipped, "
                f"{len(summary['failed'])} failed")
    for f in summary["failed"]:
        logger.warning(f"  ✗ {f['team']}: user {f['id']} → {f['status']}")
    return summary


# ── Users commands ────────────────────────────────────────────────────────────

VALID_ROLES = {"viewer", "editor", "admin", "basic"}


def cmd_users_create_from_csv(
    users_api: UsersAPI,
    csv_path: str,
    dry_run: bool,
    default_role: str = "viewer",
) -> None:
    """
    Create users from a CSV with at minimum name and email columns.
    Skips users that already exist (idempotent — safe to re-run).

    Optional columns:
      role   — viewer | editor | admin | basic  (default: viewer)

    Extra columns (team, group1, etc.) are silently ignored so existing
    team-mapping CSVs can be passed directly.

    Batches in chunks of 10K. Job polling has a 15-minute timeout per batch.
    """
    rows = read_csv(csv_path)
    if not rows:
        logger.warning("CSV is empty — nothing to do")
        return

    # ── Bulk fetch existing users once ───────────────────────────────────────
    logger.info("Fetching existing users from LinearB (bulk)...")
    all_lb_users = list(users_api.list())
    # Primary emails AND merged-identity emails: an address that only lives on
    # a connected git/PM identity is still an existing person, not a new user.
    existing_emails = {e for u in all_lb_users for e in user_emails(u)}
    logger.info(f"  → {len(all_lb_users)} user(s) already in LinearB")

    # ── Build create list ─────────────────────────────────────────────────────
    to_create = []
    already_exist = 0

    for row in rows:
        email = row.get("email", "").strip()
        name  = row.get("name",  "").strip()
        role  = row.get("role",  "").strip().lower() or default_role

        if not email or not name:
            continue
        if email.lower() in existing_emails:
            already_exist += 1
            continue
        if role not in VALID_ROLES:
            logger.warning(f"  ⚠ Invalid role '{role}' for {email} — using '{default_role}'")
            role = default_role

        to_create.append({
            "name":  name,
            "email": email,
            "permission": {
                "role":              role,
                "team_scopes":       ["All Teams"],
                "view_dev_coaching": True,
            },
        })

    logger.info(
        f"  {len(to_create)} new user(s) to create, "
        f"{already_exist} already exist (skipped)"
    )

    if not to_create:
        logger.info("All users already exist — nothing to do")
        return

    for u in to_create:
        action = "WOULD CREATE" if dry_run else "Queuing"
        logger.info(f"  {action}: {u['name']} <{u['email']}> (role: {u['permission']['role']})")

    if dry_run:
        logger.info(f"[DRY RUN] Would create {len(to_create)} user(s) — no API calls made")
        return

    # ── Batch create in chunks of 10K ────────────────────────────────────────
    total_batches = (len(to_create) + 9999) // 10000
    for i in range(0, len(to_create), 10000):
        chunk = to_create[i:i + 10000]
        batch_num = i // 10000 + 1
        logger.info(
            f"  Submitting batch {batch_num}/{total_batches} "
            f"({len(chunk)} user(s))..."
        )
        users_api.create_and_wait(chunk)

    logger.info(f"✓ Created {len(to_create)} user(s) successfully")


def cmd_users_delete_by_csv(
    users_api: UsersAPI,
    csv_path: str,
    dry_run: bool,
) -> dict:
    """
    Delete users listed by email in a CSV.
    Requires an 'email' column — extra columns (name, team) are ignored,
    so a teams-format CSV can be passed directly.
    Duplicate emails are deduplicated automatically.
    Warns if a user is not found.
    Returns {"failed": N}: deletes LinearB refused (not-found isn't a failure).
    """
    failed = 0
    rows = read_csv(csv_path)
    # Deduplicate while preserving order (dict.fromkeys trick)
    emails = list(dict.fromkeys(
        r["email"].strip() for r in rows if r.get("email", "").strip()
    ))
    logger.info(f"Deleting {len(emails)} unique user(s) from {csv_path}")
    for email in emails:
        user = users_api.find_by_email(email)
        if not user:
            logger.warning(f"  ⚠ Not found: {email}")
            continue
        action = "WOULD DELETE" if dry_run else "Deleting"
        logger.info(f"  {action}: {email} (id={user['id']})")
        if not dry_run:
            try:
                users_api.delete(user["id"])
                logger.info(f"  ✓ Deleted: {email}")
            except Exception as e:
                failed += 1
                logger.error(f"  ✗ Failed {email}: {e}")
    if failed:
        logger.error(f"✗ {failed} delete(s) failed — see above")
    return {"failed": failed}


# ── Combined delete (users + teams from one CSV) ──────────────────────────────

def cmd_delete_combined(
    teams_api: TeamsAPI,
    users_api: UsersAPI,
    csv_path: str,
    dry_run: bool,
) -> dict:
    """
    Delete users and/or teams from a single CSV.
    CSV columns:
      'email'        → deletes matching users
      'team' or 'name' → deletes matching teams (after users, to avoid membership issues)
    Returns {"failed": N}: deletes LinearB refused.
    """
    failed = 0
    rows = read_csv(csv_path)
    if not rows:
        logger.warning("CSV is empty — nothing to do")
        return {"failed": 0}

    has_email = "email" in rows[0]
    team_col  = "team" if "team" in rows[0] else ("name" if "name" in rows[0] else None)

    if has_email:
        emails = [r["email"].strip() for r in rows if r.get("email", "").strip()]
        logger.info(f"--- Deleting {len(emails)} user(s) ---")
        for email in emails:
            user = users_api.find_by_email(email)
            if not user:
                logger.warning(f"  ⚠ Not found: {email}")
                continue
            action = "WOULD DELETE" if dry_run else "Deleting"
            logger.info(f"  {action}: {email} (id={user['id']})")
            if not dry_run:
                try:
                    users_api.delete(user["id"])
                    logger.info(f"  ✓ Deleted: {email}")
                except Exception as e:
                    failed += 1
                    logger.error(f"  ✗ Failed {email}: {e}")
    else:
        logger.info("No 'email' column — skipping user deletion")

    if team_col:
        names = [r[team_col].strip() for r in rows if r.get(team_col, "").strip()]
        names = list(dict.fromkeys(names))  # deduplicate, preserve order
        logger.info(f"--- Deleting {len(names)} team(s) ---")
        for name in names:
            team = teams_api.find_by_name(name)
            if not team:
                logger.warning(f"  ⚠ Not found: '{name}'")
                continue
            action = "WOULD DELETE" if dry_run else "Deleting"
            logger.info(f"  {action}: '{name}' (id={team['id']})")
            if dry_run:
                continue
            try:
                teams_api.delete(team["id"])
                logger.info(f"  ✓ Deleted: '{name}'")
            except Exception as e:
                if is_undeletable_team(e):
                    logger.warning(f"  ⚠ Skipped '{name}' — synced or unsupported team type")
                else:
                    failed += 1
                    logger.error(f"  ✗ Failed '{name}': {e}")
    else:
        logger.info("No 'team' or 'name' column — skipping team deletion")
    if failed:
        logger.error(f"✗ {failed} delete(s) failed — see above")
    return {"failed": failed}


# ── Git repositories ──────────────────────────────────────────────────────────
#
# Matching / planning live in toolkit_repos.py (pure, unit-tested). These commands
# fetch, plan, print, and — only when not dry_run — write.

_REPO_LIST_COLS = ["id", "name", "http_url", "state", "provider", "visibility", "integration_id",
                   "failing_reason", "provider_last_pushed_at", "has_webhook", "is_onprem"]


def cmd_repos_list(repos_api: RepositoriesAPI, state: str = None, integration_ids=None,
                   output: str = None) -> list[dict]:
    repos = repos_api.list(state=state, integration_ids=integration_ids)
    counts: dict[str, int] = {}
    for r in repos:
        counts[r.get("state") or "?"] = counts.get(r.get("state") or "?", 0) + 1
    if output:
        with open(output, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=_REPO_LIST_COLS, extrasaction="ignore")
            w.writeheader()
            w.writerows(repos)
        logger.info(f"  Wrote {len(repos)} repo(s) to {output}")
    else:
        for r in repos:
            logger.info(f"  [{r['id']:>10}]  {r.get('state', '?'):<13}  {r.get('http_url') or r.get('name')}")
    summary = ", ".join(f"{k}={v}" for k, v in sorted(counts.items()))
    logger.info(f"\n  Total: {len(repos)} repo(s)  ({summary or 'none'})")
    return repos


def cmd_repos_integrations(integrations_api: IntegrationsAPI) -> list[dict]:
    """List git integrations — their ids are what --integration-id takes."""
    items = integrations_api.list_git()
    if not items:
        logger.info("  No git integrations found.")
    for i in items:
        line = f"  [{i.get('id'):>8}]  {i.get('provider', '?'):<17} {i.get('name') or '':<30} {i.get('state') or ''}"
        logger.info(line + (f"  — {i['failing_reason']}" if i.get("failing_reason") else ""))
    return items


def _repo_rows(csv_path: str = None, match_patterns=None, select_all: bool = False) -> list[dict]:
    rows: list[dict] = []
    if csv_path:
        rows = toolkit_repos.read_repo_csv(csv_path)
        if not rows:
            raise ValueError(f"{csv_path} is empty")
        if not toolkit_repos.has_identifier(rows):
            cols = sorted({k for r in rows for k in r if k != "_line"})
            raise ValueError(f"{csv_path} has no repository column (found: {', '.join(cols)}). "
                             "Use one of: url / http_url, full_name (org/repo), name, id")
    for i, p in enumerate(match_patterns or [], 1):
        rows.append({"repo": p, "_line": f"--match {i}"})
    if not rows and select_all:
        rows.append({"full_name": "*", "_line": "all"})
    if not rows:
        raise ValueError("give a --csv file or --match pattern")
    return rows


def _integrations_by_name(client, rows: list[dict]) -> dict | None:
    """
    The org's git integrations, fetched only when some row has an integration value.
    Keyed by lowercased name, plus "#<id>" for every integration (named or not, live or
    not), so its values are the org's full id list: a row's id that isn't in it comes
    from another org, any id that is keeps scoping the row.
    """
    values = {(r.get(c) or "").strip() for r in rows for c in toolkit_repos.INTEGRATION_COLS}
    if not any(values):
        return None
    out = {}
    for i in IntegrationsAPI(client).list(type="git", include_invalid=True):
        if i.get("id") is None:
            continue
        out[f"#{i['id']}"] = i["id"]
        if i.get("name"):
            out.setdefault(i["name"].strip().lower(), i["id"])
    return out


def _assign_teams(plan: dict, teams_api: TeamsAPI, scope_api: TeamGitScopeAPI, dry_run: bool,
                  applied_ids: set | None) -> dict:
    """Add each planned repo to its teams' git scope (additive only). Returns counts."""
    out = {"teams": 0, "added": 0, "in_scope": 0, "errors": [], "unknown_teams": []}
    wanted = toolkit_repos.team_assignments(plan, applied_ids)
    if not wanted:
        return out
    logger.info(f"\n  Team git scope ({len(wanted)} team(s)):")
    try:
        teams = {t["name"].strip().lower(): t for t in teams_api.list() if t.get("name")}
    except Exception as exc:
        ex = toolkit_repos.redact(exc)
        # Repo changes may already be applied: record the failure on every row so the report still gets written
        for name, entries in wanted.items():
            out["errors"].append({"team": name, "error": f"couldn't list teams — {ex}"})
            for e in entries:
                e["team_results"][name] = f"error — couldn't list teams: {ex}"
        logger.error(f"    ✗ couldn't list teams — no team scopes changed: {ex}")
        return out
    for name, entries in wanted.items():
        team = teams.get(name.strip().lower())
        if not team:
            out["unknown_teams"].append(name)
            for e in entries:
                e["team_results"][name] = "unknown team"
            logger.warning(f"    ⚠ {name}: team not found — create it first (teams sync); skipped")
            continue
        out["teams"] += 1
        try:
            current = scope_api.repository_ids(team["id"])
        except Exception as exc:
            ex = toolkit_repos.redact(exc)
            out["errors"].append({"team": name, "error": f"couldn't read scope — {ex}"})
            for e in entries:
                e["team_results"][name] = f"error — couldn't read scope: {ex}"
            logger.error(f"    ✗ {name}: couldn't read its git scope — not updated: {ex}")
            continue
        ids = list(dict.fromkeys(int(e["repo"]["id"]) for e in entries))
        new = [i for i in ids if i not in current]
        for e in entries:
            e["team_results"][name] = ("already in scope" if int(e["repo"]["id"]) in current
                                       else ("would add" if dry_run else "added"))
        out["in_scope"] += len(ids) - len(new)
        if not new:
            logger.info(f"    {name}: all {len(ids)} repo(s) already in scope")
            continue
        if dry_run:
            logger.info(f"    {name}: would add {len(new)} repo(s)  ({len(ids) - len(new)} already in scope)")
            out["added"] += len(new)
            continue
        try:
            scope_api.add_repositories(team["id"], new)
            out["added"] += len(new)
            logger.info(f"    ✓ {name}: added {len(new)} repo(s)")
        except Exception as exc:                         # 400 = whole write refused, nothing changed
            ex = toolkit_repos.redact(exc)
            out["errors"].append({"team": name, "error": ex})
            for e in entries:
                if int(e["repo"]["id"]) in new:
                    e["team_results"][name] = f"error — {ex}"
            logger.error(f"    ✗ {name}: not updated — {ex}")
    return out


def cmd_repos_from_csv(
    repos_api: RepositoriesAPI,
    csv_path: str | None,
    mode: str,
    dry_run: bool,
    integration_ids=None,
    skip_failing: bool = False,
    limit: int = None,
    report: str = None,
    default_action: str = "monitored",
    pushed_since: str = None,
    match_patterns=None,
    team: str = None,
    assign_teams: bool = True,
    teams_api: TeamsAPI = None,
    scope_api: TeamGitScopeAPI = None,
) -> dict:
    """
    Plan and (unless dry_run) apply repo monitoring + team scope from a CSV and/or --match patterns.

    mode  monitored      monitor every listed repo
          not_monitored  stop monitoring every listed repo (team columns are ignored)
          apply          per-row action / desired_state / state column; default_action otherwise
          assign         no state change — add monitored repos to the team(s) in the row / --team

    Idempotent: repos already in the wanted state, and repos already in a team's scope,
    are skipped — re-run after more repos become visible to pick up only the new ones.
    Raises ValueError for unusable input.
    """
    if mode not in ("monitored", "not_monitored", "apply", "assign"):
        raise ValueError(f"unknown mode {mode!r}")
    since = toolkit_repos.parse_since(pushed_since)
    rows = _repo_rows(csv_path, match_patterns, select_all=since is not None and mode in ("monitored", "apply"))
    default = toolkit_repos.parse_action(default_action) or "monitored"

    repos = repos_api.list(integration_ids=integration_ids)
    plan = toolkit_repos.plan_repos(
        rows, repos,
        target=None if mode in ("apply", "assign") else mode,
        use_action_column=(mode == "apply"),
        default_action=default,
        skip_failing=skip_failing, limit=limit, pushed_since=since,
        integrations_by_name=_integrations_by_name(repos_api.client, rows),
        default_team=team if mode != "not_monitored" else None,
    )
    if mode == "not_monitored":
        for e in plan["entries"]:
            e["teams"] = []
    elif not assign_teams:
        for e in plan["entries"]:
            e["teams"] = []

    to_mon = [r for r in plan["todo"] if plan["targets"][int(r["id"])] == "monitored"]
    to_unmon = [r for r in plan["todo"] if plan["targets"][int(r["id"])] == "not_monitored"]
    logger.info(f"LinearB repos visible: {len(repos)} | rows matched: {plan['csv_total']}")
    if mode != "assign":
        logger.info(f"  Already in the wanted state: {len(plan['already'])}")
        logger.info(f"  To monitor: {len(to_mon)}   To stop monitoring: {len(to_unmon)}"
                    + (f"   (capped by --limit {limit}; {plan['limited']} over)" if plan["limited"] else ""))
    for key, label in (("skipped", "skipped (action is skip)"), ("skipped_failing", "skipped (failing in CSV)")):
        if plan[key]:
            logger.info(f"  {plan[key]} row(s) {label}")
    if plan["stale"]:
        unknown = sum(1 for r in plan["stale"] if not r.get("provider_last_pushed_at"))
        logger.info(f"  {len(plan['stale']) - unknown} repo(s) left out: no push since {since.date()}")
        if unknown:
            logger.info(f"  {unknown} repo(s) left out: the provider reports no push date "
                        "(common for on-prem) — list them in a CSV without --pushed-since to monitor them")
    for key, label in (("ambiguous", "match several repos — add org/repo, the URL or an integration"),
                       ("conflicts", "conflict (id vs URL, or both monitor and unmonitor)"),
                       ("invalid", "invalid (bad action or unknown integration)")):
        if plan[key]:
            logger.warning(f"  ⚠ {len(plan[key])} {label}: " + ", ".join(map(str, plan[key][:10])))
    if plan["missing"]:
        logger.warning(f"  ⚠ {len(plan['missing'])} not visible in LinearB "
                       "(not discovered — check git integration access, or deleted in the provider)")
        for label in plan["missing"][:20]:
            logger.warning(f"      {label}")
        if len(plan["missing"]) > 20:
            logger.warning(f"      … and {len(plan['missing']) - 20} more"
                           + ("" if report else " (use --report FILE for the full list)"))

    summary = {"planned": len(plan["todo"]), "monitor": len(to_mon), "unmonitor": len(to_unmon),
               "already": len(plan["already"]), "missing": len(plan["missing"]),
               "ambiguous": len(plan["ambiguous"]), "conflicts": len(plan["conflicts"]),
               "invalid": len(plan["invalid"]), "stale": len(plan["stale"]),
               "applied": 0, "rejected": [], "failed": 0, "not_attempted": 0, "error": None,
               "teams": {}, "plan": plan}

    has_teams = any(e["teams"] for e in plan["entries"])
    teams_api = teams_api or (TeamsAPI(repos_api.client) if has_teams else None)
    scope_api = scope_api or (TeamGitScopeAPI(repos_api.client) if has_teams else None)

    if dry_run:
        if has_teams:
            summary["teams"] = _assign_teams(plan, teams_api, scope_api, True, None)
        logger.info(f"\n  DRY RUN — no changes made. Would monitor {len(to_mon)}, stop monitoring "
                    f"{len(to_unmon)}" + (f", add {summary['teams']['added']} repo(s) to team scopes"
                                          if has_teams else "") + ".")
        for e in plan["entries"]:
            if e["status"] == "todo":
                e["status"] = "would_change"
        if report:
            toolkit_repos.write_repo_report(report, plan)
            logger.info(f"  Report written to {report}")
        return summary

    # Unmonitor first so a full repo quota has room for the monitors that follow.
    # A failed call stops the run; everything up to it is kept and reported.
    applied: set[int] = set()
    rejected_by_id: dict[int, dict] = {}
    failed: set[int] = set()
    not_attempted: set[int] = set()
    error = None
    for target, batch in (("not_monitored", to_unmon), ("monitored", to_mon)):
        if not batch:
            continue
        if error is not None:
            not_attempted |= {int(r["id"]) for r in batch}
            continue
        result = repos_api.set_state([r["id"] for r in batch], target)
        applied |= {int(a["id"]) for a in result["applied"] if a.get("id") is not None}
        for rej in result["rejected"]:
            rejected_by_id[int(rej.get("id"))] = rej
        summary["rejected"].extend(result["rejected"])
        if result.get("error") is not None:
            error = result["error"]
            failed |= set(result.get("failed") or [])
            not_attempted |= set(result.get("not_attempted") or [])
    summary["applied"] = len(applied)
    summary["failed"] = len(failed)
    summary["not_attempted"] = len(not_attempted)
    summary["error"] = toolkit_repos.redact(error) if error is not None else None
    if error is not None:
        maybe = isinstance(error, AmbiguousWriteError)
        logger.error(f"  ✗ Stopped: a call {'may or may not have applied' if maybe else 'failed'} "
                     f"({toolkit_repos.redact(error)}). {len(failed)} repo(s) in that call, "
                     f"{len(not_attempted)} not attempted. Safe to re-run — repos already in the "
                     "wanted state are skipped.")

    for e in plan["entries"]:
        if e["status"] != "todo":
            continue
        rid = int(e["repo"]["id"])
        if rid in applied:
            e["status"] = "changed"
        elif rid in rejected_by_id:
            rej = rejected_by_id[rid]
            code = rej.get("code") or ""
            e["status"] = "rejected"
            e["reason"] = f"{code}: {toolkit_repos.REJECTION_HINTS.get(code, rej.get('message') or '')}".strip(": ")
        elif rid in failed:
            e["status"] = "error"
            e["reason"] = toolkit_repos.redact(f"call failed, may or may not have applied — re-run: {error}")
        elif rid in not_attempted:
            e["status"] = "not_attempted"
            e["reason"] = "run stopped after an earlier error — re-run"

    if applied:
        logger.info(f"\n  ✓ {len(applied)} repo(s) updated")
    if summary["rejected"]:
        by_id = {int(r["id"]): r for r in plan["todo"]}
        logger.error(f"  ✗ {len(summary['rejected'])} rejected:")
        for rej in summary["rejected"][:20]:
            repo = by_id.get(int(rej.get("id")), {})
            code = rej.get("code") or ""
            logger.error(toolkit_repos.redact(f"      {repo.get('http_url') or rej.get('id')}: {code} — "
                                              f"{toolkit_repos.REJECTION_HINTS.get(code, rej.get('message'))}"))

    try:
        if has_teams:
            summary["teams"] = _assign_teams(plan, teams_api, scope_api, False, applied)
    finally:
        # Repo changes above are already live: the report must describe them even if the team step blows up
        if report:
            toolkit_repos.write_repo_report(report, plan)
            logger.info(f"  Report written to {report}")
    return summary


def repos_run_failed(summary: dict) -> bool:
    """True when any row couldn't be done as asked — the CLI exits 1 so automation sees it.
    Repos merely not visible yet (`missing`) and rows skipped on purpose don't count."""
    teams = summary.get("teams") or {}
    return bool(summary.get("rejected") or summary.get("error") or summary.get("failed")
                or summary.get("not_attempted") or summary.get("ambiguous")
                or summary.get("conflicts") or summary.get("invalid")
                or teams.get("errors") or teams.get("unknown_teams"))


def cmd_repos_set_state_from_csv(repos_api: RepositoriesAPI, csv_path: str, target: str,
                                 dry_run: bool, **kwargs) -> dict:
    """Monitor (target='monitored') or stop monitoring every repo in a CSV. See cmd_repos_from_csv."""
    if target not in SETTABLE_REPO_STATES:
        raise ValueError(f"target must be one of {SETTABLE_REPO_STATES}")
    return cmd_repos_from_csv(repos_api, csv_path, target, dry_run, **kwargs)


def cmd_repos_health(repos_api: RepositoriesAPI, integrations_api: IntegrationsAPI = None,
                     stale_days: int = 90, integration_ids=None, output: str = None) -> dict:
    """
    Read-only health report. Findings:
      failing_integration  a git integration is failing
      failing              repo is monitored but failing (with LinearB's reason)
      stale                monitored, no push in stale_days → candidate to stop monitoring
      active_unmonitored   not monitored but pushed in stale_days → candidate to monitor
      no_webhook           monitored cloud repo without an active webhook
    The --output CSV has an `action` column, so it can be edited and fed to `repos apply`.
    """
    from datetime import datetime, timezone
    cutoff = datetime.now(timezone.utc) - _timedelta(days=stale_days)
    repos = repos_api.list(integration_ids=integration_ids)
    findings: list[dict] = []

    if integrations_api is not None:
        for i in integrations_api.list_git():
            if (i.get("state") or "").lower() not in ("", "ok"):
                logger.warning(f"  ⚠ Git integration {i.get('id')} ({i.get('provider')}) is "
                               f"{i.get('state')}" + (f": {i['failing_reason']}" if i.get("failing_reason") else ""))
                findings.append({"id": "", "name": i.get("name") or i.get("provider"), "http_url": "",
                                 "state": i.get("state"), "finding": "failing_integration",
                                 "detail": i.get("failing_reason") or "", "provider_last_pushed_at": "",
                                 "action": "skip"})

    for r in repos:
        state = r.get("state")
        pushed = toolkit_repos.parse_timestamp(r.get("provider_last_pushed_at"))
        base = {k: r.get(k, "") for k in ("id", "name", "http_url", "state", "provider_last_pushed_at")}
        if state == "failing":
            findings.append({**base, "finding": "failing", "detail": r.get("failing_reason") or "", "action": "skip"})
        if state in toolkit_repos.MONITORED_STATES and pushed and pushed < cutoff:
            findings.append({**base, "finding": "stale", "detail": f"no push in {stale_days}+ days",
                             "action": "unmonitor"})
        if state in toolkit_repos.UNMONITORED_STATES and pushed and pushed >= cutoff:
            findings.append({**base, "finding": "active_unmonitored",
                             "detail": f"pushed within {stale_days} days", "action": "monitor"})
        if state == "monitored" and r.get("has_webhook") is False and not r.get("is_onprem"):
            findings.append({**base, "finding": "no_webhook",
                             "detail": "no active webhook — data may arrive later than usual", "action": "skip"})

    counts: dict[str, int] = {}
    for f in findings:
        counts[f["finding"]] = counts.get(f["finding"], 0) + 1
    states: dict[str, int] = {}
    for r in repos:
        states[r.get("state") or "?"] = states.get(r.get("state") or "?", 0) + 1
    logger.info(f"  Repos: {len(repos)}  (" + ", ".join(f"{k}={v}" for k, v in sorted(states.items())) + ")")
    labels = {"failing_integration": "failing git integrations", "failing": "failing repos",
              "stale": f"monitored, no push in {stale_days}+ days (candidates to stop monitoring)",
              "active_unmonitored": f"not monitored, pushed in the last {stale_days} days (candidates to monitor)",
              "no_webhook": "monitored without an active webhook"}
    for key, label in labels.items():
        logger.info(f"  {counts.get(key, 0):>5}  {label}")
    for f in [f for f in findings if f["finding"] == "failing"][:10]:
        logger.info(f"         {f['http_url'] or f['name']}: {f['detail'] or 'no reason given'}")

    if output:
        cols = ["id", "name", "http_url", "state", "finding", "detail", "provider_last_pushed_at", "action"]
        with open(output, "w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=cols, extrasaction="ignore")
            w.writeheader()
            w.writerows(findings)
        logger.info(f"\n  Report written to {output}  (edit `action`, then: linearb_ops.py --dry-run "
                    f"repos apply --csv {output})")
    return {"repos": len(repos), "counts": counts, "findings": findings}


# ── Argument parser ───────────────────────────────────────────────────────────


# ── Users: identity-aware reconcile / primary / prune ─────────────────────────
#
# LinearB merges several identities (LinearB logins, git and PM accounts) under
# one user. These commands work with those merged identities. The public API can
# unmerge (POST /users/{id}/unmerge) but has no merge endpoint, and set-primary
# refuses an identity outside the group — so split users are
# reported for merging in the LinearB UI, and an unmerge can't be undone here.
#
# Logging policy (same as sync): CSV-provided data and LinearB ids only. Emails
# that come from the API are shown by domain ("*@acme.com"), never in full.

def _mask(email) -> str:
    domain = email_domain(email)
    return f"*@{domain}" if domain else "no email"


def _team_subtree_ids(teams_api: TeamsAPI, names: list[str]) -> set[int]:
    """Ids of the named teams and all their descendants. Unknown name → ValueError."""
    names = [clean_team_name(n) for n in names]
    teams = list(teams_api.list())
    by_name = {t["name"].lower(): t for t in teams}
    missing = [n for n in names if n.lower() not in by_name]
    if missing:
        raise ValueError(f"team(s) not found: {missing}")
    children: dict = {}
    for t in teams:
        children.setdefault(t.get("parent_id"), []).append(t["id"])
    ids, stack = set(), [by_name[n.lower()]["id"] for n in names]
    while stack:
        tid = stack.pop()
        if tid not in ids:
            ids.add(tid)
            stack.extend(children.get(tid, []))
    return ids


def _users_on_teams(users: list[dict], team_ids) -> list[dict]:
    if team_ids is None:
        return users
    return [u for u in users if any(m.get("id") in team_ids for m in u.get("team_membership") or [])]


def _create_users(users_api: UsersAPI, payload: list[dict], dry_run: bool, label: str, summary: dict) -> int:
    """Create users in 10K batches; returns how many were (or would be) created."""
    if not payload:
        return 0
    verb = "WOULD CREATE" if dry_run else "Creating"
    for u in payload:
        logger.info(f"  {verb} {label}: {u['name']} <{u['email']}>")
    if dry_run:
        return len(payload)
    created = 0
    for i in range(0, len(payload), 10000):
        chunk = payload[i:i + 10000]
        try:
            job = users_api.create_and_wait(chunk) or {}
            errors = job.get("errors") or []
            ok = (job.get("summary") or {}).get("successful")
            # No summary: count the chunk minus what the job rejected, so the
            # same rows aren't reported as both created and failed
            created += max(len(chunk) - len(errors), 0) if ok is None else ok
            # Items the job rejected (wait_for_job already logged them)
            for err in errors:
                who = err.get("email") or err.get("name") if isinstance(err, dict) else None
                summary["failed"].append({"email": who or "?", "action": label,
                                          "error": (err.get("error") if isinstance(err, dict) else str(err))})
        except JobPendingError:
            raise       # may still finish: submitting more, or re-running, could create duplicates
        except Exception as e:
            logger.error(f"  ✗ {label} batch of {len(chunk)} failed: {e}")
            summary["failed"].extend({"email": u["email"], "action": label, "error": str(e)} for u in chunk)
    return created


def _set_primaries(users_api: UsersAPI, plan: list[tuple]) -> tuple[int, list[tuple]]:
    """
    Run set_primary for each (key, user_id, origin_id); returns
    (succeeded, [(key, error), ...]).

    set_primary isn't safely re-sendable (the user's id changes on success),
    so an ambiguous outcome (AmbiguousWriteError: timeout / 502 / 504) is
    verified with one re-read of users afterwards: after a successful
    set-primary the unified user's id equals the new primary's origin_id.
    """
    ok, failed, unsure = 0, [], []
    for key, uid, oid in plan:
        try:
            users_api.set_primary(uid, oid)
            ok += 1
        except AmbiguousWriteError as e:
            logger.warning(f"  ? set primary of user id {uid} → identity {oid}: outcome unknown, will verify")
            unsure.append((key, uid, oid, e))
        except Exception as e:
            failed.append((key, e))
    if unsure:
        logger.info(f"  Re-reading users to verify {len(unsure)} uncertain primary change(s)...")
        try:
            ids = {u.get("id") for u in users_api.list()}
        except Exception as e:
            ids = set()
            logger.error(f"  ✗ could not re-read users to verify: {e}")
        for key, uid, oid, e in unsure:
            if oid in ids:
                logger.info(f"  ✓ verified: user id {uid} now has primary identity {oid}")
                ok += 1
            else:
                failed.append((key, e))
    return ok, failed


def cmd_users_reconcile(
    users_api: UsersAPI,
    csv_path: str,
    dry_run: bool,
    rename: bool = False,
    set_primary: bool = False,
    create_missing: bool = False,
    create_logins: bool = False,
    role: str = "viewer",
    unmerge_invalid: bool = False,
) -> dict:
    """
    Match a CSV of people (name, email) against LinearB users — by primary
    email OR any merged identity's email — and report each as:

      resolved   exactly one LinearB user
      not found  no LinearB user has the email
      split      several LinearB users have it (merge them in the LinearB UI)
      invalid    one LinearB user matches several CSV emails (unmerge in the UI)

    Optional fixes, each only for the categories where it is safe:
      unmerge_invalid split an invalid user: the person whose email is the
                      user's primary keeps it; identities carrying the other
                      CSV people's emails become standalone users. IRREVERSIBLE
                      via the API (no merge endpoint) — only the LinearB UI can
                      merge them back. Skipped when the primary's email isn't
                      in the CSV (no safe keeper).
      create_missing  create "not found" people (role `role`)
      create_logins   create a LinearB login for resolved people who only exist
                      as git/PM identities. The new login appears as a split on
                      the next run — merge it into the identity in the LinearB UI.
      set_primary     make the identity whose email matches the CSV the primary
      rename          set the LinearB name to the CSV name

    Order: unmerge → create → logins → primary → rename. Users are re-fetched
    after an unmerge (split-out people then resolve on their own) and after a
    primary change (the unified user's id/name follow the primary).

    Returns a summary dict; `failed` lists every write that didn't go through.
    """
    if role not in VALID_ROLES:
        raise ValueError(f"role must be one of {sorted(VALID_ROLES)}, got {role!r}")
    rows = read_csv(csv_path)
    desired = [{"name": (r.get("name") or "").strip(), "email": (r.get("email") or "").strip()}
               for r in rows]
    summary = {"resolved": 0, "unresolved": 0, "split": 0, "invalid": 0, "unmerged": 0,
               "created": 0, "logins_created": 0, "primary_set": 0, "renamed": 0, "failed": []}
    if not desired:
        logger.warning("CSV is empty — nothing to do")
        return summary

    logger.info("Fetching all users and their merged identities (bulk)...")
    res = resolve_users(desired, users_api.list())
    summary.update(resolved=len(res.resolved), unresolved=len(res.unresolved),
                   split=len(res.split), invalid=len(res.invalid))
    logger.info(f"  {res.counts()}")

    for row in res.unresolved.values():
        logger.info(f"  ? not found: {row['email']}")
    for row, users in res.split.values():
        logger.warning(f"  ⚠ split: {row['email']} is on LinearB users "
                       f"{sorted(u.get('id') for u in users)} — merge them in the LinearB UI")
    for user, emails in res.invalid:
        logger.warning(f"  ⚠ invalid: LinearB user id {user.get('id')} matches several CSV emails "
                       f"{emails} — split it with --unmerge-invalid or in the LinearB UI")

    def permission():
        return {"role": role, "team_scopes": ["All Teams"], "view_dev_coaching": False}

    # ── 0. Split wrongly-merged users ────────────────────────────────────────
    if res.invalid:
        if unmerge_invalid:
            verb = "WOULD UNMERGE" if dry_run else "Unmerging"
            csv_names = {norm_email(d["email"]): d["name"] for d in desired if d["email"]}
            for user, emails in res.invalid:
                uid = user.get("id")
                keeper, split_out = plan_unmerge(user, emails)
                if keeper is None:
                    logger.warning(f"  ⚠ user id {uid}: primary email is not one of {emails} — "
                                   f"can't tell who keeps it; fix in the LinearB UI")
                    continue
                # Same person under several CSV emails: that merge is correct — keep it
                unclear = unclear_unmerges(keeper, emails, csv_names)
                if unclear:
                    logger.warning(f"  ⚠ user id {uid}: {sorted(unclear)} have the same (or no) CSV name as "
                                   f"{keeper} — may be one person under several emails; not unmerging "
                                   f"{'them' if len(unclear) > 1 else 'it'}")
                    split_out = [i for i in split_out if norm_email(i.get("email")) not in unclear]
                    if not split_out:
                        continue
                if not split_out:
                    logger.warning(f"  ⚠ user id {uid}: no non-primary identity carries "
                                   f"{sorted(set(emails) - {keeper})} — fix in the LinearB UI")
                    continue
                ids = [i["origin_id"] for i in split_out]
                for i in split_out:
                    logger.info(f"  {verb} identity {i['origin_id']} ({describe_source(i)}, "
                                f"{norm_email(i.get('email'))}) out of user id {uid} — {keeper} keeps it")
                if dry_run:
                    summary["unmerged"] += len(ids)
                    continue
                try:
                    users_api.unmerge(uid, ids)
                    summary["unmerged"] += len(ids)
                except Exception as e:
                    logger.error(f"  ✗ unmerge failed for user id {uid}: {e}")
                    summary["failed"].append({"email": keeper, "action": "unmerge", "error": str(e)})
            if dry_run and summary["unmerged"]:
                logger.info("  ℹ Split-out people are re-matched after a real run; this dry run "
                            "doesn't show the later steps for them")
            if summary["unmerged"] and not dry_run:
                logger.info("  ⚠ Unmerges can only be undone in the LinearB UI. Split-out users keep the "
                            "original user's team memberships — review them. Re-fetching users...")
                res = resolve_users(desired, users_api.list())
                logger.info(f"  {res.counts()}")
        else:
            logger.info(f"  {len(res.invalid)} wrongly merged user(s) — re-run with --unmerge-invalid "
                        f"to split them (irreversible via the API)")

    # ── 1. Create people who don't exist at all ──────────────────────────────
    if res.unresolved:
        if create_missing:
            nameless = [r["email"] for r in res.unresolved.values() if not r["name"]]
            for email in nameless:
                logger.warning(f"  ⚠ {email}: no name in CSV — not created")
            payload = [{"name": r["name"], "email": r["email"], "permission": permission()}
                       for r in res.unresolved.values() if r["name"]]
            summary["created"] = _create_users(users_api, payload, dry_run, "user", summary)
        else:
            logger.info(f"  {len(res.unresolved)} not found — re-run with --create-missing to create them")

    # ── 2. LinearB logins for git/PM-only people ─────────────────────────────
    no_login = [(row, u) for row, u in res.resolved.values() if not has_linearb_login(u)]
    if no_login:
        if create_logins:
            payload = [{"name": row["name"] or (u.get("name") or ""), "email": row["email"],
                        "permission": permission()} for row, u in no_login]
            payload = [p for p in payload if p["name"]]
            summary["logins_created"] = _create_users(users_api, payload, dry_run, "login", summary)
            if summary["logins_created"]:
                logger.info("  ℹ New logins show as split on the next run — merge each into its "
                            "existing identity in the LinearB UI")
        else:
            logger.info(f"  {len(no_login)} resolved user(s) have no LinearB login — "
                        f"re-run with --create-logins to create them")

    # ── 3. Primary identity = the CSV email ──────────────────────────────────
    primary_plan = [(row, u, ident) for row, u in res.resolved.values()
                    if (ident := plan_primary_by_email(u, row["email"]))]
    if primary_plan:
        if set_primary:
            verb = "WOULD SET" if dry_run else "Setting"
            for row, u, ident in primary_plan:
                logger.info(f"  {verb} primary of user id {u['id']} → {row['email']} "
                            f"({describe_source(ident)}, identity {ident['origin_id']})")
            if dry_run:
                summary["primary_set"] += len(primary_plan)
            else:
                ok, failed = _set_primaries(
                    users_api, [(row["email"], u["id"], ident["origin_id"]) for row, u, ident in primary_plan])
                summary["primary_set"] += ok
                for email, e in failed:
                    logger.error(f"  ✗ set primary failed for {email}: {e}")
                    summary["failed"].append({"email": email, "action": "primary", "error": str(e)})
            if rename and summary["primary_set"] and not dry_run:
                logger.info("  Re-fetching users after primary changes...")
                res = resolve_users(desired, users_api.list())
        else:
            logger.info(f"  {len(primary_plan)} user(s) have the CSV email on a non-primary identity — "
                        f"re-run with --set-primary to make it primary")

    # ── 4. Names ─────────────────────────────────────────────────────────────
    rename_plan = [(row, u) for row, u in res.resolved.values()
                   if row["name"] and row["name"] != (u.get("name") or "")]
    if rename_plan:
        if rename:
            verb = "WOULD RENAME" if dry_run else "Renaming"
            for row, u in rename_plan:
                logger.info(f"  {verb} {row['email']}: '{u.get('name') or ''}' → '{row['name']}'")
                if dry_run:
                    summary["renamed"] += 1
                    continue
                try:
                    users_api.update(u["id"], name=row["name"])
                    summary["renamed"] += 1
                except Exception as e:
                    logger.error(f"  ✗ rename failed for {row['email']}: {e}")
                    summary["failed"].append({"email": row["email"], "action": "rename", "error": str(e)})
        else:
            logger.info(f"  {len(rename_plan)} user(s) have a different name in LinearB — "
                        f"re-run with --rename to update them")

    tag = " [DRY RUN]" if dry_run else ""
    logger.info(f"Done{tag}: unmerged {summary['unmerged']}, created {summary['created']}, "
                f"logins {summary['logins_created']}, "
                f"primary {summary['primary_set']}, renamed {summary['renamed']}, "
                f"failed {len(summary['failed'])}")
    return summary


def cmd_users_primary(
    users_api: UsersAPI,
    teams_api: TeamsAPI,
    priority: list[str],
    dry_run: bool,
    domains: list[str] = None,
    allow_no_email: bool = False,
    team_names: list[str] = None,
    list_sources: bool = False,
) -> dict:
    """
    Set each user's primary identity by source priority, e.g.
    ["linearb", "git"] = a LinearB login if they have one, else a git identity.

    Tokens: "linearb"; a category (git, pm, hr, collaboration, cicd, sso, ai) or
    sensor_type_id; or any other text, matched against the integration name
    ("github", "jira"). The first token a user has wins; if their current primary
    is already of that source nothing changes. The new primary must have an
    email (unless allow_no_email) on one of `domains` (when given).

    list_sources=True only reports which sources exist (users per source).
    Returns a summary dict.
    """
    team_ids = _team_subtree_ids(teams_api, team_names) if team_names else None
    logger.info("Fetching all users and their merged identities (bulk)...")
    users = _users_on_teams(list(users_api.list()), team_ids)

    if list_sources:
        counts = source_counts(users)
        logger.info(f"Identity sources across {len(users)} user(s) (users having each):")
        for label, n in sorted(counts.items(), key=lambda kv: -kv[1]):
            logger.info(f"  {n:>6}  {label}")
        return {"users": len(users), "sources": counts}

    if not priority:
        raise ValueError("priority is required (use list_sources to see what's available)")
    domain_set = normalize_domains(domains) if domains else None

    all_identities = [i for u in users for i in identities(u)]
    for token in priority:
        if not any(matches_source(i, token) for i in all_identities):
            logger.warning(f"  ⚠ priority '{token}' matches no identity in scope (see --list-sources)")

    plan = []
    for u in users:
        new = plan_primary_by_source(u, priority, require_email=not allow_no_email, domains=domain_set)
        if new is not None:
            plan.append((u, new))

    summary = {"users": len(users), "planned": len(plan), "updated": 0, "failed": []}
    order = " > ".join(priority)
    if not plan:
        logger.info(f"Nothing to do: every user's primary already follows {order}")
        return summary

    logger.info(f"{len(plan)} of {len(users)} user(s) will get a new primary ({order}):")
    for u, new in plan:
        cur = current_primary(u)
        logger.info(f"  user id {u['id']}: {describe_source(cur) if cur else 'unknown source'} "
                    f"<{_mask(u.get('email'))}> → {describe_source(new)} <{_mask(new.get('email'))}> "
                    f"(identity {new['origin_id']})")
    if dry_run:
        logger.info(f"[DRY RUN] No changes made ({len(plan)} planned)")
        summary["updated"] = len(plan)
        return summary

    ok, failed = _set_primaries(users_api, [(u["id"], u["id"], new["origin_id"]) for u, new in plan])
    summary["updated"] = ok
    for uid, e in failed:
        logger.error(f"  ✗ user id {uid}: set primary failed: {e}")
        summary["failed"].append({"user_id": uid, "error": str(e)})
    logger.info(f"Done: {summary['updated']} primary identit(ies) set, {len(summary['failed'])} failed")
    return summary


def cmd_teams_prune(
    teams_api: TeamsAPI,
    users_api: UsersAPI,
    domains: list[str],
    dry_run: bool,
    team_names: list[str] = None,
) -> dict:
    """
    Remove team members with no email on an allowed domain (bots, personal
    accounts, GitHub noreply addresses). A user is kept when their primary email
    OR any merged identity's email is on an allowed domain, so someone whose
    primary happens to be a noreply address isn't removed.

    Refuses to run when no user at all has an email on `domains` — a typo there
    would otherwise empty every team.
    Returns {planned, removed, failed}.
    """
    domain_set = normalize_domains(domains or [])
    if not domain_set:
        raise ValueError("at least one domain is required")
    team_ids = _team_subtree_ids(teams_api, team_names) if team_names else None

    logger.info("Fetching all users and their team memberships (bulk)...")
    users = list(users_api.list())
    if not any(email_domain(e) in domain_set for u in users for e in user_emails(u)):
        raise ValueError(f"no user has an email on {sorted(domain_set)} — check the domain spelling")

    plan = plan_removals(users, domain_set, team_ids)
    summary = {"planned": len(plan), "removed": 0, "failed": []}
    if not plan:
        logger.info(f"Nothing to do: every team member has an email on {sorted(domain_set)}")
        return summary

    by_team: dict = {}
    for r in plan:
        by_team.setdefault((r.team_name, r.team_id), []).append(r)
    logger.info(f"{len(plan)} membership(s) to remove across {len(by_team)} team(s):")
    for (name, tid), items in sorted(by_team.items(), key=lambda kv: kv[0][0].lower()):
        logger.info(f"  {name} (id={tid}): {len(items)} member(s)")
        for r in items:
            logger.info(f"    - user id {r.user_id} <{_mask(r.user_email)}>")

    if dry_run:
        logger.info(f"[DRY RUN] Would remove {len(plan)} membership(s)")
        summary["removed"] = len(plan)
        return summary

    for r in plan:
        try:
            teams_api.remove_member(r.team_id, r.user_id)
            summary["removed"] += 1
        except Exception as e:
            logger.error(f"  ✗ {r.team_name}: remove user id {r.user_id} failed: {e}")
            summary["failed"].append({"team": r.team_name, "user_id": r.user_id, "error": str(e)})
    logger.info(f"Done: {summary['removed']} removed, {len(summary['failed'])} failed")
    return summary



def _iso_date_arg(value: str) -> str:
    """argparse type: YYYY-MM-DD, rejected before any API call (exit 2)."""
    try:
        _date.fromisoformat(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"must be YYYY-MM-DD, got {value!r}")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="LinearB Operations CLI",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--mode", "-m", choices=["auto", "local", "ci"], default="auto")
    add_config_argument(parser)
    parser.add_argument("--dry-run", "-n", action="store_true",
                        help="Print what would happen; make no API calls")

    sub = parser.add_subparsers(dest="resource", required=True)

    # ── teams ──────────────────────────────────────────────────────────────────
    teams_p  = sub.add_parser("teams", help="Manage LinearB teams")
    teams_sub = teams_p.add_subparsers(dest="action", required=True)

    tl = teams_sub.add_parser("list", help="List all teams")
    tl.add_argument("--search", help="Filter by name")
    tl.add_argument("--tree", action="store_true",
        help="Show the parent/child hierarchy as an indented tree")

    te = teams_sub.add_parser("export",
        help="Write all teams, hierarchy and members to a CSV for sync-hierarchy (e.g. org migration)")
    te.add_argument("--csv", metavar="FILE", required=True, help="Output CSV path")

    tc = teams_sub.add_parser("create", help="Create a single team")
    tc.add_argument("--name",     required=True)
    tc.add_argument("--initials", help="1-3 char abbreviation")
    tc.add_argument("--color",    help="Hex color e.g. #3B48B3")
    tc.add_argument("--parent",   help="Parent team name")

    ts = teams_sub.add_parser("sync",
        help="Sync teams: config.yaml (no --csv) or full user+team+membership workflow (--csv)")
    ts.add_argument("--csv", metavar="FILE",
        help="CSV with columns: name, email, team  (one row per user-team assignment)")

    th = teams_sub.add_parser("sync-hierarchy",
        help="Create/re-parent a team hierarchy from CSV, create users, add memberships")
    th.add_argument("--csv", metavar="FILE", required=True,
        help="CSV with name, email and hierarchy columns (one row per person-team)")
    th.add_argument("--level-cols", nargs="+", metavar="COL",
        help="Hierarchy columns, outermost first (e.g. org department team). "
             "Default: group1, group2, ... then team")
    th.add_argument("--direct", action="store_true",
        help="Members of a team that has sub-teams go to a '<Team> (Direct)' sub-team")
    th.add_argument("--in-place", action="store_true",
        help="Never move existing teams; only create missing ones and add members")
    th.add_argument("--full-org", action="store_true",
        help="The CSV covers the whole org: move teams in its top column to the top level "
             "(default: leave them under their current parent, safe for partial CSVs)")
    th.add_argument("--joined-at", metavar="YYYY-MM-DD", type=_iso_date_arg,
        help="Join date for rows without a joined_at column (default: 365 days ago)")

    td = teams_sub.add_parser("delete", help="Delete team(s)")
    td_group = td.add_mutually_exclusive_group(required=True)
    td_group.add_argument("--team-id", type=int, help="Delete a single team by ID")
    td_group.add_argument("--csv",     metavar="FILE",
        help="CSV with 'name' column — bulk delete teams by name")

    tm = teams_sub.add_parser("members", help="View or modify team members")
    tm.add_argument("--team-id",   type=int, required=True)
    tm.add_argument("--add-email", help="Email to add")
    tm.add_argument("--joined-at", help="Join date (yyyy-mm-dd); default: one year ago")
    tm.add_argument("--remove",    help="User ID or email to remove")

    tb = teams_sub.add_parser("backdate",
        help="Move existing memberships' joined_at back to a date (never forward)")
    tb.add_argument("--joined-at", required=True, metavar="YYYY-MM-DD",
        help="Target join date for all current memberships")
    tb.add_argument("--team-id", type=int, action="append", dest="team_ids",
        help="Limit to this team id (repeatable); default is all teams")

    tp = teams_sub.add_parser("prune",
        help="Remove team members with no email on an allowed domain (bots, personal, noreply)")
    tp.add_argument("--domain", action="append", metavar="DOMAIN", required=True,
        help="Allowed email domain (repeatable), e.g. acme.com")
    tp.add_argument("--team", action="append", metavar="NAME", dest="teams",
        help="Only this team and its sub-teams (repeatable); default is all teams")

    # ── users ──────────────────────────────────────────────────────────────────
    users_p   = sub.add_parser("users", help="Manage LinearB users")
    users_sub = users_p.add_subparsers(dest="action", required=True)

    ud = users_sub.add_parser("delete", help="Delete users by email from a CSV")
    ud.add_argument("--csv", metavar="FILE", required=True,
        help="CSV with 'email' column")

    ur = users_sub.add_parser("reconcile",
        help="Match a CSV of people to LinearB users (incl. merged identities); report and fix")
    ur.add_argument("--csv", metavar="FILE", required=True, help="CSV with 'email' (and 'name') columns")
    ur.add_argument("--create-missing", action="store_true", help="Create people not found in LinearB")
    ur.add_argument("--create-logins", action="store_true",
        help="Create a LinearB login for people who only exist as git/PM identities")
    ur.add_argument("--set-primary", action="store_true",
        help="Make the identity whose email matches the CSV the primary")
    ur.add_argument("--rename", action="store_true", help="Set LinearB names to the CSV names")
    ur.add_argument("--unmerge-invalid", action="store_true",
        help="Split users wrongly merged across several CSV people (the primary's owner keeps the "
             "user). Irreversible via the API — only the LinearB UI can merge them back")
    ur.add_argument("--role", default="viewer", choices=sorted(VALID_ROLES),
        help="Role for created users/logins (default: viewer)")

    up = users_sub.add_parser("primary",
        help="Set each user's primary identity by source priority (e.g. linearb, then git)")
    up.add_argument("--priority", nargs="+", metavar="SOURCE",
        help="Sources in order of preference: 'linearb', a category (git, pm, hr, collaboration, "
             "cicd, sso, ai) or sensor_type_id, or an integration name (github, jira, ...)")
    up.add_argument("--list-sources", action="store_true",
        help="Print the identity sources in the account (users per source) and exit")
    up.add_argument("--domain", action="append", metavar="DOMAIN",
        help="Only switch to identities with an email on this domain (repeatable)")
    up.add_argument("--allow-no-email", action="store_true",
        help="Allow switching to an identity with no email (skipped by default)")
    up.add_argument("--team", action="append", metavar="NAME", dest="teams",
        help="Only users on this team or its sub-teams (repeatable)")

    # ── repos ──────────────────────────────────────────────────────────────────
    repos_p   = sub.add_parser("repos",
        help="Git repositories: list, monitor / unmonitor, assign to teams, health")
    repos_sub = repos_p.add_subparsers(dest="action", required=True)

    def _integration_arg(p):
        p.add_argument("--integration-id", type=int, action="append", dest="integration_ids",
            metavar="ID", help="Only repos of this git integration (repeatable; see `repos integrations`)")

    rl = repos_sub.add_parser("list", help="List repos and their monitoring state")
    rl.add_argument("--state", choices=["monitored", "not_monitored", "failing", "discovered"])
    _integration_arg(rl)
    rl.add_argument("--output", metavar="FILE", help="Write the list to a CSV instead of the log")

    repos_sub.add_parser("integrations", help="List git integrations (ids for --integration-id)")

    repo_input_help = ("CSV of repos: any one of url / http_url / ssh_url, full_name (org/repo, "
                       "wildcards ok), name, id — or a plain list, one repo per line")
    for action, verb in (("monitor", "Start monitoring the listed repos"),
                         ("unmonitor", "Stop monitoring the listed repos"),
                         ("apply", "Monitor / unmonitor per row (action column)"),
                         ("assign", "Add monitored repos to teams' git scope (no state change)")):
        rp = repos_sub.add_parser(action, help=verb)
        rp.add_argument("--csv", metavar="FILE", help=repo_input_help)
        rp.add_argument("--match", action="append", metavar="PATTERN", dest="match_patterns",
            help="Repo pattern instead of / besides a CSV, e.g. 'acme/*' or 'svc-*' (repeatable)")
        _integration_arg(rp)
        rp.add_argument("--report", metavar="FILE",
            help="Write one line per CSV row with what happened (changed, already, not_visible, …)")
        if action != "assign":
            rp.add_argument("--limit", type=int, metavar="N",
                help="Change at most N repos (stay under the org's repo quota)")
        if action in ("monitor", "apply"):
            rp.add_argument("--skip-failing", action="store_true",
                help="Skip CSV rows whose 'state' column is 'failing' (e.g. an old org's export)")
            rp.add_argument("--pushed-since", metavar="DATE|90d",
                help="Only monitor repos pushed since this date (YYYY-MM-DD) or span (90d, 12w, 6m). "
                     "Without --csv/--match this selects every repo")
        if action in ("monitor", "apply", "assign"):
            rp.add_argument("--team", metavar="NAME",
                help="Team for rows without a team column value (repos join its git scope)")
        if action in ("monitor", "apply"):
            rp.add_argument("--no-teams", action="store_true",
                help="Ignore team columns — change monitoring only")
        if action == "apply":
            rp.add_argument("--default-action", choices=["monitor", "unmonitor", "skip"], default="monitor",
                help="Action for rows with no action / desired_state / state value (default: monitor)")

    rh = repos_sub.add_parser("health", help="Read-only report: failing, stale and unmonitored-but-active repos")
    rh.add_argument("--stale-days", type=int, default=90, metavar="N",
        help="No push in N days = stale (default 90)")
    _integration_arg(rh)
    rh.add_argument("--output", metavar="FILE", help="Write findings to a CSV (usable with `repos apply`)")

    # ── delete (combined) ──────────────────────────────────────────────────────
    dc = sub.add_parser("delete",
        help="Delete users and/or teams from a single CSV (email + team/name columns)")
    dc.add_argument("--csv", metavar="FILE", required=True,
        help="CSV with 'email' and/or 'team'/'name' columns")

    return parser


# ── Main ──────────────────────────────────────────────────────────────────────

def main():
    try:
        _run()
    except JobPendingError as e:
        logger.error(f"✗ {e}")
        sys.exit(1)


def _run():
    parser = build_parser()
    args   = parser.parse_args()

    cfg = load_config(args.config)

    cfg = resolve_secrets(cfg, args.mode)

    api_key = cfg.get("linearb_api_key", "")
    if not api_key or api_key.startswith("YOUR_"):
        logger.error("linearb_api_key is not set — aborting")
        sys.exit(1)

    client     = LinearBClient(api_key, rate_limit_per_min=(cfg.get("linearb") or {}).get("rate_limit_per_min"))
    teams_api  = TeamsAPI(client)
    users_api  = UsersAPI(client)

    if args.resource == "teams":
        if args.action == "list":
            cmd_teams_list(teams_api, args, users_api)

        elif args.action == "export":
            if not cmd_teams_export(teams_api, users_api, args.csv, dry_run=args.dry_run)["teams"]:
                sys.exit(1)

        elif args.action == "create":
            cmd_teams_create(teams_api, args, args.dry_run)

        elif args.action == "sync":
            if args.csv:
                if cmd_teams_sync_csv(teams_api, users_api, args.csv, args.dry_run)["failed"]:
                    sys.exit(1)
            else:
                cmd_teams_sync_config(teams_api, cfg, args.dry_run)

        elif args.action == "sync-hierarchy":
            # Only bad input maps to exit 2; any other error keeps its traceback.
            try:
                summary = cmd_teams_sync_hierarchical_csv(
                    teams_api, users_api, args.csv, args.dry_run,
                    default_joined_at=args.joined_at, level_cols=args.level_cols,
                    direct=args.direct, in_place=args.in_place, full_org=args.full_org,
                )
            except HierarchyInputError as e:
                logger.error(str(e))
                sys.exit(2)
            if summary["failed"]:
                sys.exit(1)

        elif args.action == "delete":
            if args.team_id:
                cmd_teams_delete_by_id(teams_api, args, args.dry_run)
            else:
                if cmd_teams_delete_by_csv(teams_api, args.csv, args.dry_run)["failed"]:
                    sys.exit(1)

        elif args.action == "members":
            cmd_teams_members(teams_api, args, args.dry_run)

        elif args.action == "backdate":
            try:
                summary = cmd_teams_backdate(teams_api, args.joined_at, args.dry_run,
                                             team_ids=args.team_ids)
            except ValueError as e:
                logger.error(str(e))
                sys.exit(2)
            if summary["failed"]:
                sys.exit(1)

        elif args.action == "prune":
            try:
                summary = cmd_teams_prune(teams_api, users_api, args.domain, args.dry_run,
                                          team_names=args.teams)
            except ValueError as e:
                logger.error(str(e))
                sys.exit(2)
            if summary["failed"]:
                sys.exit(1)

    elif args.resource == "users":
        if args.action == "delete":
            if cmd_users_delete_by_csv(users_api, args.csv, args.dry_run)["failed"]:
                sys.exit(1)

        elif args.action == "reconcile":
            summary = cmd_users_reconcile(
                users_api, args.csv, args.dry_run,
                rename=args.rename, set_primary=args.set_primary,
                create_missing=args.create_missing, create_logins=args.create_logins,
                role=args.role, unmerge_invalid=args.unmerge_invalid,
            )
            if summary["failed"]:
                sys.exit(1)

        elif args.action == "primary":
            try:
                summary = cmd_users_primary(
                    users_api, teams_api, args.priority, args.dry_run,
                    domains=args.domain, allow_no_email=args.allow_no_email,
                    team_names=args.teams, list_sources=args.list_sources,
                )
            except ValueError as e:
                logger.error(str(e))
                sys.exit(2)
            if summary.get("failed"):
                sys.exit(1)

    elif args.resource == "repos":
        repos_api = RepositoriesAPI(client)
        if args.action == "list":
            cmd_repos_list(repos_api, state=args.state, integration_ids=args.integration_ids,
                           output=args.output)
        elif args.action == "integrations":
            cmd_repos_integrations(IntegrationsAPI(client))
        elif args.action == "health":
            cmd_repos_health(repos_api, IntegrationsAPI(client), stale_days=args.stale_days,
                             integration_ids=args.integration_ids, output=args.output)
        else:
            mode = {"monitor": "monitored", "unmonitor": "not_monitored",
                    "apply": "apply", "assign": "assign"}[args.action]
            try:
                summary = cmd_repos_from_csv(
                    repos_api, args.csv, mode, args.dry_run,
                    integration_ids=args.integration_ids,
                    skip_failing=getattr(args, "skip_failing", False),
                    limit=getattr(args, "limit", None), report=args.report,
                    default_action=getattr(args, "default_action", "monitor"),
                    pushed_since=getattr(args, "pushed_since", None),
                    match_patterns=args.match_patterns,
                    team=getattr(args, "team", None),
                    assign_teams=not getattr(args, "no_teams", False),
                    teams_api=teams_api,
                )
            except ValueError as e:
                logger.error(str(e))
                sys.exit(2)
            if repos_run_failed(summary):
                sys.exit(1)

    elif args.resource == "delete":
        if cmd_delete_combined(teams_api, users_api, args.csv, args.dry_run)["failed"]:
            sys.exit(1)


if __name__ == "__main__":
    main()
