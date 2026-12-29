#!/usr/bin/env python3
"""
LinearB Setup Wizard
────────────────────
A guided, interactive interface for common LinearB operations.
No prior setup required — just run this script and follow the prompts.

Usage:
  python wizard.py

What it does:
  1. Checks config.yaml for your LinearB API key — prompts and saves it if missing.
  2. Presents a menu of operations:
       [1] List all teams          (connection test)
       [2] Bulk upload teams       (CSV → users + teams + memberships)
       [3] Bulk delete users       (CSV → remove users by email)
       [4] Create a single team    (interactive)
  3. For CSV operations: shows the expected format, runs a dry-run first,
     then asks for confirmation before making any real changes.
"""

from __future__ import annotations

import argparse
import getpass
import os
import random
import re
import sys
import yaml
import logging
from datetime import date as _date

from linearb.client import JobPendingError, LinearBClient
from linearb.teams import TeamsAPI, RANDOM_COLORS
from linearb.users import UsersAPI
from linearb.repositories import RepositoriesAPI
from linearb.integrations import IntegrationsAPI
import toolkit_repos
import csv_formats
from csv_formats import CsvFormat
from flow_migrate import run_migration as _run_flow_migration, MigrationResult, DEFAULT_JOINED_AT as _FLOW_DEFAULT_JOINED_AT
from connectors.flow import FlowClient, FlowAuthError
from linearb_ops import (
    cmd_teams_sync_csv,
    cmd_teams_sync_hierarchical_csv,
    cmd_teams_export,
    format_team_tree,
    is_undeletable_team,
    team_member_counts,
    HierarchyInputError,
    cmd_users_create_from_csv,
    cmd_users_delete_by_csv,
    cmd_teams_delete_by_csv,
    cmd_teams_backdate,
    cmd_teams_prune,
    cmd_users_primary,
    cmd_users_reconcile,
    cmd_repos_from_csv,
    cmd_repos_health,
)

# ── Logging ───────────────────────────────────────────────────────────────────
from toolkit_config import add_config_argument, register_config_secrets
from toolkit_logging import setup_logging

setup_logging()
logger = logging.getLogger(__name__)

# ── ANSI colours ──────────────────────────────────────────────────────────────
# Off when output isn't a terminal or NO_COLOR is set (https://no-color.org).
_COLOR = sys.stdout.isatty() and not os.environ.get("NO_COLOR") and os.environ.get("TERM") != "dumb"
BOLD   = "\033[1m"  if _COLOR else ""
GREEN  = "\033[92m" if _COLOR else ""
CYAN   = "\033[96m" if _COLOR else ""
YELLOW = "\033[93m" if _COLOR else ""
RED    = "\033[91m" if _COLOR else ""
DIM    = "\033[2m"  if _COLOR else ""
RESET  = "\033[0m"  if _COLOR else ""

CONFIG_PATH = "config.yaml"
ENV_PATH    = ".env"


# ── Config helpers ─────────────────────────────────────────────────────────────

def _load_config() -> dict:
    try:
        with open(CONFIG_PATH) as f:
            return yaml.safe_load(f) or {}
    except FileNotFoundError:
        return {}


def _load_env_file() -> dict:
    """Read key=value pairs from .env, ignoring comments and blank lines."""
    result = {}
    try:
        with open(ENV_PATH, encoding="utf-8-sig") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, value = line.partition("=")
                result[key.strip()] = value.strip()
    except FileNotFoundError:
        pass
    return result


def _save_env_vars(updates: dict) -> None:
    """
    Write or update key=value entries in .env.
    Existing keys are overwritten in-place; new keys are appended.
    """
    lines = []
    try:
        with open(ENV_PATH, encoding="utf-8-sig") as f:
            lines = f.readlines()
    except FileNotFoundError:
        pass

    written = set()
    new_lines = []
    for line in lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            key = stripped.partition("=")[0].strip()
            if key in updates:
                new_lines.append(f"{key}={updates[key]}\n")
                written.add(key)
                continue
        new_lines.append(line)

    for key, value in updates.items():
        if key not in written:
            new_lines.append(f"{key}={value}\n")

    with open(ENV_PATH, "w", encoding="utf-8") as f:
        f.writelines(new_lines)


def _ensure_credentials(cfg: dict) -> dict:
    """
    Resolve LinearB API key and org ID from (in priority order):
      1. Environment variables already in the shell
      2. .env file (gitignored)
      3. config.yaml (placeholder values are ignored)
    If still missing, prompt the user and save to .env (never to config.yaml).
    """
    env_file = _load_env_file()
    to_save  = {}

    # Merge .env values into the environment so the rest of the app sees them
    for key, value in env_file.items():
        if key not in os.environ:
            os.environ[key] = value

    api_key = (
        os.environ.get("LINEARB_API_KEY")
        or cfg.get("linearb_api_key", "")
    )
    if not api_key or api_key.startswith("YOUR_"):
        print(f"\n{BOLD}LinearB API Key not found.{RESET}")
        print(f"{DIM}Find it in LinearB → Settings → API Keys.{RESET}")
        api_key = getpass.getpass("  Enter your LinearB API key (input hidden): ").strip()
        if not api_key:
            print(f"{RED}API key cannot be empty. Exiting.{RESET}")
            sys.exit(1)
        to_save["LINEARB_API_KEY"] = api_key
    cfg["linearb_api_key"] = api_key

    org_id = (
        os.environ.get("LINEARB_ORG_ID")
        or cfg.get("linearb_org_id", "")
    )
    if not org_id:
        print(f"\n{BOLD}LinearB Org ID not set.{RESET}")
        print(f"{DIM}Find it in LinearB → Settings → General (numeric ID).{RESET}")
        org_id = input("  Enter your LinearB Org ID (or press Enter to skip): ").strip()
        if org_id:
            to_save["LINEARB_ORG_ID"] = org_id
    if org_id:
        cfg["linearb_org_id"] = org_id

    if to_save:
        _save_env_vars(to_save)
        print(f"\n{GREEN}✓ Credentials saved to {ENV_PATH} (gitignored){RESET}")

    return cfg


# ── CSV format examples ────────────────────────────────────────────────────────

def _show_csv_format(fmt: CsvFormat):
    """Columns / Example / Good to know for one CSV (see csv_formats.py)."""
    style = csv_formats.Style(bold=BOLD, dim=DIM, cyan=CYAN, yellow=YELLOW, reset=RESET)
    print(csv_formats.render(fmt, style))


def _clean_path(raw: str) -> str:
    """A typed or drag-and-dropped path: quotes, escaped spaces and ~ handled."""
    p = raw.strip()
    if len(p) >= 2 and p[0] == p[-1] and p[0] in "'\"":
        p = p[1:-1]
    p = p.replace("\\ ", " ")
    return os.path.expanduser(p)


def _is_untouched_sample(path: str, fmt: CsvFormat) -> bool:
    import io, csv as _csv
    buf = io.StringIO()
    w = _csv.writer(buf)
    w.writerow(fmt.header)
    w.writerows(fmt.rows)
    try:
        with open(path, newline="", encoding="utf-8-sig") as f:
            return f.read().replace("\r\n", "\n") == buf.getvalue().replace("\r\n", "\n")
    except OSError:
        return False


def _save_sample(fmt: CsvFormat) -> str | None:
    path = os.path.abspath(fmt.sample_name)
    if os.path.exists(path):
        ans = input(f"  {fmt.sample_name} already exists. Overwrite it? [y/N]: ").strip().lower()
        if ans not in ("y", "yes"):
            print(f"  {DIM}Kept the existing file: {path}{RESET}")
            return path
    try:
        csv_formats.write_sample(fmt, path)
    except OSError as e:
        print(f"  {RED}✗ Couldn't save the sample: {e}{RESET}")
        return None
    print(f"  {GREEN}✓ Saved {path}{RESET}")
    print(f"  {DIM}It has the header and {len(fmt.rows)} example row(s). Open it in Excel or Sheets, "
          f"replace the examples with your own rows and save it as CSV.{RESET}")
    return path


def _check_csv_path(raw: str, fmt: CsvFormat | None) -> str | None:
    """The cleaned path if it's a usable CSV, else None after saying what's wrong."""
    path = _clean_path(raw)
    if os.path.isdir(path):
        print(f"  {YELLOW}That's a folder. Enter the CSV file inside it.{RESET}")
    elif not os.path.isfile(path):
        print(f"  {YELLOW}File not found: {path} — check the path and try again.{RESET}")
    elif fmt and _is_untouched_sample(path, fmt):
        print(f"  {YELLOW}That's the sample with the example rows still in it. Replace them with "
              f"your own data, save the file, then enter its path again.{RESET}")
    else:
        return path
    return None


def _ask_csv_path(fmt: CsvFormat | None = None) -> str | None:
    """
    Get the CSV to use. With a format, first ask whether the file is ready:
      [1] enter its path   [2] save a sample to fill in   Enter = back to menu
    (a path typed straight at that question is accepted too). Then ask for the path
    until it points at a usable file; Enter goes back to the menu.
    """
    if fmt:
        print(f"  {BOLD}Do you have your CSV file ready?{RESET}")
        print(f"    {CYAN}[1]{RESET} Yes — enter its path")
        print(f"    {CYAN}[2]{RESET} No  — save a sample CSV I can fill in")
        print(f"    {DIM}Enter = back to menu{RESET}")
        while True:
            choice = input("  Choice: ").strip()
            if not choice:
                print(f"  {DIM}Back to the menu.{RESET}")
                return None
            if choice == "1":
                break
            if choice == "2":
                saved = _save_sample(fmt)
                if saved:
                    print(f"\n  {DIM}When it's filled in, enter its path below — or press Enter to "
                          f"go back to the menu and come back later.{RESET}")
                break
            if len(choice) > 2:                     # a path pasted straight in
                path = _check_csv_path(choice, fmt)
                if path:
                    return path
                break
            print(f"  {YELLOW}Type 1 or 2, or press Enter to go back.{RESET}")

    print()
    print(f"  {DIM}Tip: you can drag the file into this window instead of typing its path.{RESET}")
    while True:
        raw = input("  CSV file path: ")
        if not raw.strip():
            print(f"  {DIM}No file chosen — back to the menu.{RESET}")
            return None
        path = _check_csv_path(raw, fmt)
        if path:
            return path


def _show_team_csv_example():
    _show_csv_format(csv_formats.TEAMS_FLAT)


def _show_user_create_csv_example():
    _show_csv_format(csv_formats.USERS_CREATE)


def _do_bulk_user_create(users_api: UsersAPI, **_):
    _show_user_create_csv_example()

    csv_path = _ask_csv_path(csv_formats.USERS_CREATE)
    if not csv_path:
        return

    print(f"\n{BOLD}Step 1 — Dry run (no changes will be made):{RESET}\n")
    cmd_users_create_from_csv(users_api, csv_path, dry_run=True)

    print(f"\n{BOLD}Step 2 — Review the output above.{RESET}")
    confirm = input(
        f"  Type {CYAN}yes{RESET} to create these users, or anything else to cancel: "
    ).strip().lower()

    if confirm == "yes":
        print(f"\n{BOLD}Creating users...{RESET}\n")
        cmd_users_create_from_csv(users_api, csv_path, dry_run=False)
        print(f"\n{GREEN}✓ Done!{RESET}")
    else:
        print(f"{YELLOW}Cancelled — no changes made.{RESET}")


def _show_user_delete_csv_example():
    _show_csv_format(csv_formats.USERS_DELETE)


# ── CSV validators ────────────────────────────────────────────────────────────

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

# Roles that qualify a user for LinearB survey participation (basic is minimum)
_SURVEY_ROLES = {"admin", "editor", "viewer", "basic"}


def _get_member_role(user: dict):
    """Extract role from a user/member dict — checks permission.role then top-level fields."""
    perm = user.get("permission") or {}
    role = perm.get("role") or user.get("role") or user.get("user_role")
    return role.lower().strip() if role else None


def _validate_team_csv(path: str) -> tuple[list[str], list[str]]:
    """
    Pre-flight checks for the team upload CSV (name, email, team).

    Returns (issues, warnings):
      issues   — hard errors that block the operation (bad emails, missing fields, short team names)
      warnings — informational only (duplicate user-team pairs are auto-skipped)
    """
    from linearb_ops import read_csv
    issues = []
    warnings = []
    try:
        rows = read_csv(path)
    except Exception as e:
        return [f"Could not read file: {e}"], []

    if not rows:
        return ["CSV is empty or contains only a header row"], []

    missing_cols = {"name", "email", "team"} - set(rows[0].keys())
    if missing_cols:
        issues.append(f"Missing required column(s): {', '.join(sorted(missing_cols))}")
        return issues, []  # can't validate rows without the columns

    seen = set()
    for i, row in enumerate(rows, start=2):  # row 1 is header
        name  = row.get("name",  "").strip()
        email = row.get("email", "").strip()
        team  = row.get("team",  "").strip()

        if not name:
            issues.append(f"Row {i}: 'name' is empty")
        if not email:
            issues.append(f"Row {i}: 'email' is empty")
        elif not _EMAIL_RE.match(email):
            issues.append(f"Row {i}: invalid email address — '{email}'")
        if not team:
            issues.append(f"Row {i}: 'team' is empty")
        elif len(team) < 3:
            issues.append(f"Row {i}: team name '{team}' is too short (LinearB minimum is 3 chars)")
        elif not team[0].isalpha():
            issues.append(f"Row {i}: team name '{team}' must start with a letter")

        key = (email.lower(), team.lower())
        if key in seen:
            warnings.append(f"Row {i}: duplicate entry — {email} → {team} (will be skipped)")
        seen.add(key)

    return issues, warnings


def _validate_user_delete_csv(path: str) -> tuple[list[str], list[str]]:
    """
    Pre-flight checks for the user delete CSV.
    Only requires an 'email' column — extra columns (name, team) are ignored,
    so a teams-format CSV can be passed directly.

    Returns (issues, warnings):
      issues   — hard errors that block the operation (bad emails, missing column)
      warnings — informational only (duplicate emails are auto-deduplicated)
    """
    from linearb_ops import read_csv
    issues = []
    warnings = []
    try:
        rows = read_csv(path)
    except Exception as e:
        return [f"Could not read file: {e}"], []

    if not rows:
        return ["CSV is empty or contains only a header row"], []

    if "email" not in rows[0]:
        return ["Missing required column: 'email'"], []

    seen = set()
    for i, row in enumerate(rows, start=2):
        email = row.get("email", "").strip()
        if not email:
            issues.append(f"Row {i}: 'email' is empty")
        elif not _EMAIL_RE.match(email):
            issues.append(f"Row {i}: invalid email address — '{email}'")
        elif email.lower() in seen:
            warnings.append(f"Row {i}: duplicate email — {email} (will be skipped)")
        seen.add(email.lower())

    return issues, warnings


def _print_validation_result(issues: list[str], path: str) -> bool:
    """Print validation results. Returns True if valid (no issues), False otherwise."""
    row_word = "issue" if len(issues) == 1 else "issues"
    if not issues:
        print(f"  {GREEN}✓ CSV looks good — no issues found{RESET}")
        return True
    print(f"  {RED}✗ Found {len(issues)} {row_word} in {os.path.basename(path)}:{RESET}")
    for issue in issues:
        print(f"    {YELLOW}• {issue}{RESET}")
    print(f"\n  {DIM}Fix the issues above and try again.{RESET}")
    return False


# ── Health check ──────────────────────────────────────────────────────────────

def _do_health_check(teams_api: TeamsAPI, users_api=None, **_):
    """
    Verify API connectivity and validate token ↔ org ID correlation.

    Checks:
      1. API key is valid (teams list succeeds)
      2. Which organisation the token is scoped to (from user response)
      3. Whether the stored org ID matches the token's org (warns if mismatch)
    """
    print(f"\n{BOLD}Running health check...{RESET}\n")
    cfg = _load_config()
    stored_org_id = (
        os.environ.get("LINEARB_ORG_ID")
        or cfg.get("linearb_org_id", "")
        or ""
    )

    # ── Step 1: Verify token works ────────────────────────────────────────────
    try:
        teams = list(teams_api.list())
        print(f"  {GREEN}✓ API key is valid{RESET}")
        print(f"  {GREEN}✓ Teams visible: {len(teams)}{RESET}")
        if teams:
            sample = ", ".join(t["name"] for t in teams[:3])
            suffix = f" (+ {len(teams) - 3} more)" if len(teams) > 3 else ""
            print(f"  {DIM}  e.g. {sample}{suffix}{RESET}")
    except Exception as e:
        print(f"  {RED}✗ API key invalid or connection failed: {e}{RESET}")
        print(f"  {DIM}Check your API key in .env or config.yaml.{RESET}")
        return

    # ── Step 2: Detect actual org from token ──────────────────────────────────
    # LinearB returns organization_id on every user object.
    # Fetch one user to discover which org this token is scoped to.
    actual_org_id = None
    if users_api:
        try:
            for u in users_api.list(page_size=1):
                actual_org_id = str(u.get("organization_id", "")).strip()
                break
        except Exception:
            pass  # non-fatal — org check is informational

    if actual_org_id:
        print(f"\n  {BOLD}Organisation:{RESET} {actual_org_id}")
        if stored_org_id:
            if stored_org_id.strip() == actual_org_id:
                print(f"  {GREEN}✓ Org ID matches stored value ({stored_org_id}){RESET}")
            else:
                print(
                    f"  {YELLOW}⚠ Org ID mismatch!{RESET}\n"
                    f"    Token is scoped to:  {actual_org_id}\n"
                    f"    Config/env has:      {stored_org_id}\n"
                    f"  {DIM}The token determines which org is used — the stored value is informational only.\n"
                    f"  Update LINEARB_ORG_ID in your .env to match if needed.{RESET}"
                )
        else:
            print(f"  {DIM}  (LINEARB_ORG_ID not set — token org is {actual_org_id}){RESET}")
    else:
        print(f"  {DIM}  (Could not determine org ID from token){RESET}")

    print(f"\n  {GREEN}Health check complete.{RESET}")


# ── Shared helpers ────────────────────────────────────────────────────────────

def _prompt_joined_at() -> str:
    """
    Ask the user for a default team join date.
    Accepts YYYY-MM-DD or Enter (defaults to one year ago).
    If the CSV has a 'joined_at' column those values take priority per row.
    """
    from datetime import timedelta
    one_year_ago = (_date.today() - timedelta(days=365)).isoformat()
    print(f"\n{BOLD}Team join date{RESET}")
    print(f"  {DIM}Used when adding users to teams. If your CSV has a 'joined_at' column")
    print(f"  those values are used per row — this is the fallback for rows without one.{RESET}")
    raw = input(f"  Enter default join date (YYYY-MM-DD) or press Enter for 1 year ago [{one_year_ago}]: ").strip()
    if not raw:
        print(f"  {DIM}Using: {one_year_ago}{RESET}")
        return one_year_ago
    # Basic validation
    try:
        _date.fromisoformat(raw)
        print(f"  {DIM}Using: {raw}{RESET}")
        return raw
    except ValueError:
        print(f"  {YELLOW}Invalid date format — using 1 year ago: {one_year_ago}{RESET}")
        return one_year_ago


# ── Operation handlers ─────────────────────────────────────────────────────────

def _do_backdate_memberships(teams_api: TeamsAPI, **_):
    """Move existing memberships' joined_at back to a chosen date. Dry-run first."""
    print(f"\n{BOLD}Backdate team membership join dates{RESET}")
    print(f"  {DIM}Sets joined_at on existing memberships. Only dates later than the")
    print(f"  target are changed — nothing is moved forward. Deleted users are skipped.{RESET}\n")

    raw = input("  Target join date (YYYY-MM-DD): ").strip()
    try:
        joined_at = _date.fromisoformat(raw).isoformat()
    except ValueError:
        print(f"  {RED}✗ '{raw}' is not a valid YYYY-MM-DD date — cancelled.{RESET}")
        return

    scope = input("  Team ids to limit to (comma-separated), or Enter for ALL teams: ").strip()
    team_ids = None
    if scope:
        try:
            team_ids = [int(x) for x in scope.split(",") if x.strip()]
        except ValueError:
            print(f"  {RED}✗ Team ids must be numbers — cancelled.{RESET}")
            return

    print(f"\n{BOLD}Dry run{RESET} {DIM}(no changes made){RESET}\n")
    summary = cmd_teams_backdate(teams_api, joined_at, dry_run=True, team_ids=team_ids)
    if summary["updated"] == 0:
        print(f"\n  {GREEN}Nothing to change.{RESET}")
        return

    print(f"\n  {summary['updated']} membership(s) across {summary['teams']} team(s) "
          f"will be set to {joined_at}.")
    confirm = input("  Type yes to confirm, anything else to cancel: ").strip().lower()
    if confirm != "yes":
        print(f"  {YELLOW}Cancelled — no changes made.{RESET}")
        return

    summary = cmd_teams_backdate(teams_api, joined_at, dry_run=False, team_ids=team_ids)
    if summary["failed"]:
        print(f"\n  {YELLOW}⚠ {len(summary['failed'])} membership(s) not updated — see log above. "
              f"Safe to re-run.{RESET}")
    else:
        print(f"\n  {GREEN}✓ {summary['updated']} membership(s) updated.{RESET}")


# ── Merged identities: reconcile / primary / prune ────────────────────────────

def _yes_no(prompt: str) -> bool:
    return input(f"  {prompt} [y/N]: ").strip().lower() in ("y", "yes")


def _prompt_list(prompt: str) -> list[str]:
    raw = input(f"  {prompt}: ").strip()
    return [x.strip() for x in raw.split(",") if x.strip()]


def _show_reconcile_csv_example():
    _show_csv_format(csv_formats.USERS_RECONCILE)


def _do_user_reconcile(users_api: UsersAPI, **_):
    """Report how CSV people map to LinearB users (incl. merged identities); optionally fix."""
    _show_reconcile_csv_example()
    csv_path = _ask_csv_path(csv_formats.USERS_RECONCILE)
    if not csv_path:
        return

    print(f"\n{BOLD}Which fixes should be applied?{RESET} {DIM}(Enter = report only){RESET}")
    opts = {
        "create_missing": _yes_no("Create people not found in LinearB?"),
        "create_logins":  _yes_no("Create LinearB logins for people who only exist as git/Jira identities?"),
        "set_primary":    _yes_no("Make the identity matching the CSV email the primary?"),
        "rename":         _yes_no("Rename users to match the CSV names?"),
        "unmerge_invalid": _yes_no(f"Split users wrongly merged across several CSV people? "
                                   f"{YELLOW}(only the LinearB UI can undo this){RESET}"),
    }

    # Splitting runs as its own confirmed step: the dry run can't plan the later
    # fixes for people who only appear once split out, so after a real split the
    # rest is dry-run again against fresh data and confirmed separately.
    other_fixes = {**opts, "unmerge_invalid": False}
    if opts["unmerge_invalid"]:
        split_only = {k: False for k in opts} | {"unmerge_invalid": True}
        print(f"\n{BOLD}Step 1 of 2 — split wrongly merged users{RESET}")
        if _reconcile_step(users_api, csv_path, split_only) is None:
            return
        if not any(other_fixes.values()):
            return
        print(f"\n{BOLD}Step 2 of 2 — remaining fixes{RESET} {DIM}(planned against the users as they are now){RESET}")
    _reconcile_step(users_api, csv_path, other_fixes)


def _reconcile_step(users_api: UsersAPI, csv_path: str, opts: dict):
    """
    Dry-run cmd_users_reconcile with `opts`, confirm with exact "yes", then apply.
    Returns the real-run summary, {} when there was nothing to change, or None
    when the user cancelled.
    """
    print(f"\n{BOLD}Dry run{RESET} {DIM}(no changes made){RESET}\n")
    summary = cmd_users_reconcile(users_api, csv_path, dry_run=True, **opts)
    pending = (summary["unmerged"] + summary["created"] + summary["logins_created"]
               + summary["primary_set"] + summary["renamed"])
    if not pending:
        print(f"\n  {GREEN}Nothing to change.{RESET}")
        return {}

    if summary["unmerged"]:
        print(f"\n  {YELLOW}⚠ {summary['unmerged']} identit(ies) will be split out. The API can't merge "
              f"them back — only the LinearB UI can.{RESET}")
    confirm = input(f"\n  Type {CYAN}yes{RESET} to apply {pending} change(s), or anything else to cancel: ")
    if confirm != "yes":
        print(f"  {YELLOW}Cancelled — no changes made.{RESET}")
        return None
    summary = cmd_users_reconcile(users_api, csv_path, dry_run=False, **opts)
    if summary["failed"]:
        print(f"\n  {YELLOW}⚠ {len(summary['failed'])} change(s) failed — see log above. Safe to re-run.{RESET}")
    else:
        print(f"\n  {GREEN}✓ Done!{RESET}")
    return summary


def _do_set_primary_identities(teams_api: TeamsAPI, users_api: UsersAPI, **_):
    """Set each user's primary identity by source priority. Dry-run first."""
    print(f"\n{BOLD}Set primary identities by source{RESET}")
    print(f"  {DIM}Each LinearB user can have several merged identities (LinearB login, GitHub,")
    print(f"  Jira, ...). This picks which one is primary, by source preference.{RESET}\n")

    teams = _prompt_list("Limit to these teams and their sub-teams (comma-separated), or Enter for ALL")
    try:
        cmd_users_primary(users_api, teams_api, None, dry_run=True, team_names=teams or None,
                          list_sources=True)
    except ValueError as e:
        print(f"  {RED}✗ {e} — cancelled.{RESET}")
        return

    print(f"\n  {DIM}Sources: 'linearb', a category (git, pm, hr, collaboration, cicd, sso, ai),")
    print(f"  or an integration name from the list above (github, jira, ...).{RESET}")
    priority = [p.lower() for p in _prompt_list("Priority, most preferred first (e.g. linearb,git)")]
    if not priority:
        print(f"{YELLOW}No priority entered — returning to menu.{RESET}")
        return
    domains = _prompt_list("Only switch to emails on these domains (comma-separated), or Enter for any")

    print(f"\n{BOLD}Dry run{RESET} {DIM}(no changes made){RESET}\n")
    kwargs = dict(domains=domains or None, team_names=teams or None)
    summary = cmd_users_primary(users_api, teams_api, priority, dry_run=True, **kwargs)
    if not summary["planned"]:
        print(f"\n  {GREEN}Nothing to change.{RESET}")
        return

    confirm = input(f"\n  Type {CYAN}yes{RESET} to set {summary['planned']} primary identit(ies), "
                    f"or anything else to cancel: ")
    if confirm != "yes":
        print(f"  {YELLOW}Cancelled — no changes made.{RESET}")
        return
    summary = cmd_users_primary(users_api, teams_api, priority, dry_run=False, **kwargs)
    if summary["failed"]:
        print(f"\n  {YELLOW}⚠ {len(summary['failed'])} failed — see log above. Safe to re-run.{RESET}")
    else:
        print(f"\n  {GREEN}✓ {summary['updated']} primary identit(ies) set.{RESET}")


def _do_prune_members(teams_api: TeamsAPI, users_api: UsersAPI, **_):
    """Remove team members with no email on the company's domains. Dry-run first."""
    print(f"\n{BOLD}Remove non-company team members{RESET}")
    print(f"  {DIM}Removes members with no email on an allowed domain (bots, personal accounts,")
    print(f"  GitHub noreply). Anyone with an allowed email on ANY merged identity is kept.")
    print(f"  Users are only removed from teams — they are not deleted.{RESET}\n")

    domains = _prompt_list("Allowed email domains (comma-separated, e.g. acme.com)")
    if not domains:
        print(f"{YELLOW}No domain entered — returning to menu.{RESET}")
        return
    teams = _prompt_list("Limit to these teams and their sub-teams (comma-separated), or Enter for ALL")

    print(f"\n{BOLD}Dry run{RESET} {DIM}(no changes made){RESET}\n")
    try:
        summary = cmd_teams_prune(teams_api, users_api, domains, dry_run=True, team_names=teams or None)
    except ValueError as e:
        print(f"  {RED}✗ {e} — cancelled.{RESET}")
        return
    if not summary["planned"]:
        print(f"\n  {GREEN}Nothing to change.{RESET}")
        return

    confirm = input(f"\n  Type {CYAN}yes{RESET} to remove {summary['planned']} membership(s), "
                    f"or anything else to cancel: ")
    if confirm != "yes":
        print(f"  {YELLOW}Cancelled — no changes made.{RESET}")
        return
    summary = cmd_teams_prune(teams_api, users_api, domains, dry_run=False, team_names=teams or None)
    if summary["failed"]:
        print(f"\n  {YELLOW}⚠ {len(summary['failed'])} removal(s) failed — see log above. Safe to re-run.{RESET}")
    else:
        print(f"\n  {GREEN}✓ {summary['removed']} membership(s) removed.{RESET}")



def _do_export_teams(teams_api: TeamsAPI, users_api: UsersAPI, **_):
    """Read-only: write teams + hierarchy + members to a CSV for option [5] in another org."""
    print(f"\n{BOLD}Export teams to CSV{RESET}  {DIM}(read-only — nothing in LinearB changes){RESET}\n")
    print("  Writes every team, its parent chain (group1, group2, ...) and its members with")
    print("  their join dates. Load the file into another org with option [5], answering")
    print("  'y' to \"Does this CSV cover your whole org?\".\n")
    path = input("  Output CSV path [teams_export.csv]: ").strip() or "teams_export.csv"
    if os.path.exists(path) and input(
        f"  {YELLOW}{path} exists — overwrite? [y/N]: {RESET}"
    ).strip().lower() != "y":
        print(f"  {DIM}Cancelled.{RESET}")
        return
    stats = cmd_teams_export(teams_api, users_api, path)
    if not stats["teams"]:
        print(f"\n  {YELLOW}⚠ No teams to export — {path} has a header row only.{RESET}")
        return
    print(f"\n  {GREEN}✓ {stats['teams']} team(s), {stats['memberships']} membership(s) → {path}{RESET}")
    if stats.get("duplicate_email") or stats.get("unclear_root"):
        print(f"  {YELLOW}⚠ Some rows need attention — see the warnings above.{RESET}")


def _repos_format(mode: str) -> CsvFormat:
    return {"monitored": csv_formats.REPOS_MONITOR, "not_monitored": csv_formats.REPOS_UNMONITOR,
            "apply": csv_formats.REPOS_APPLY, "assign": csv_formats.REPOS_ASSIGN}[mode]


def _show_repos_csv_example(mode: str = "monitored"):
    _show_csv_format(_repos_format(mode))


def _pick_git_integration(client) -> list[int] | None:
    """Let the user pick one git integration when the org has several. None = all."""
    try:
        items = IntegrationsAPI(client).list_git()
    except Exception as e:                                      # listing is a convenience only
        logger.debug(f"Could not list integrations: {e}")
        return None
    if len(items) <= 1:
        return None
    print(f"\n  {BOLD}This org has {len(items)} git integrations:{RESET}")
    for n, i in enumerate(items, 1):
        state = i.get("state") or ""
        flag = f"  {YELLOW}({state}){RESET}" if state and state != "ok" else ""
        print(f"    [{n}] {i.get('provider', '?'):<16} {i.get('name') or ''}  {DIM}id {i.get('id')}{RESET}{flag}")
    while True:
        raw = input("  Limit to one? Enter its number, or press Enter for all: ").strip()
        if not raw:
            return None
        if raw.isdigit() and 1 <= int(raw) <= len(items):
            return [int(items[int(raw) - 1]["id"])]
        print(f"  {YELLOW}Enter a number from 1 to {len(items)}, or press Enter for all.{RESET}")


def _csv_columns(csv_path: str) -> set[str]:
    try:
        rows = toolkit_repos.read_repo_csv(csv_path)
    except ValueError:
        return set()
    return {k for r in rows[:1] for k in r}


def _run_repo_csv(teams_api: TeamsAPI, csv_path: str, mode: str, verb: str, **kwargs):
    """Dry run → confirm with exact 'yes' → live run. Shared by the repo wizard options."""
    repos_api = RepositoriesAPI(teams_api.client)
    report = os.path.splitext(csv_path)[0] + "_repo_report.csv"
    kwargs = dict(kwargs, report=report, teams_api=teams_api)

    print(f"\n{BOLD}Dry run{RESET} {DIM}(no changes made){RESET}\n")
    try:
        summary = cmd_repos_from_csv(repos_api, csv_path, mode, dry_run=True, **kwargs)
    except ValueError as e:
        print(f"  {RED}✗ {e} — cancelled.{RESET}")
        return
    team_adds = (summary["teams"] or {}).get("added", 0)
    if not summary["planned"] and not team_adds:
        print(f"\n  {GREEN}Nothing to change.{RESET}  {DIM}Report: {report}{RESET}")
        return

    parts = []
    if summary["monitor"]:
        parts.append(f"monitor {summary['monitor']}")
    if summary["unmonitor"]:
        parts.append(f"stop monitoring {summary['unmonitor']}")
    if team_adds:
        parts.append(f"add {team_adds} repo(s) to team scopes")
    confirm = input(f"\n  Type {CYAN}yes{RESET} to {', '.join(parts)}, or anything else to cancel: ")
    if confirm != "yes":
        print(f"  {YELLOW}Cancelled — no changes made.{RESET}")
        return

    summary = cmd_repos_from_csv(repos_api, csv_path, mode, dry_run=False, **kwargs)
    if summary.get("error"):
        print(f"\n  {RED}✗ Stopped after an error — {summary['failed']} repo(s) may or may not have "
              f"changed, {summary['not_attempted']} not attempted. Safe to re-run. "
              f"Details in {report}.{RESET}")
    if summary["rejected"]:
        print(f"\n  {YELLOW}⚠ {len(summary['rejected'])} repo(s) rejected — reasons in {report}.{RESET}")
    if summary["applied"]:
        print(f"\n  {GREEN}✓ {summary['applied']} repo(s) {verb}.{RESET}")
    teams = summary["teams"] or {}
    if teams.get("added"):
        print(f"  {GREEN}✓ {teams['added']} repo(s) added to team scopes.{RESET}")
    if teams.get("errors") or teams.get("unknown_teams"):
        print(f"  {YELLOW}⚠ Some team assignments were not made — see {report}.{RESET}")
    if summary["missing"]:
        print(f"  {DIM}{summary['missing']} repo(s) not visible in LinearB yet — re-run once the git "
              f"integration can see them.{RESET}")
    print(f"  {DIM}Full report: {report}{RESET}")


def _do_bulk_repo_monitor(teams_api: TeamsAPI, **_):
    """Monitor / stop monitoring repos from a CSV. Dry-run first, then confirm with 'yes'."""
    print(f"  {BOLD}What would you like to do?{RESET}")
    print(f"    [1] Monitor the repos in the CSV")
    print(f"    [2] Stop monitoring the repos in the CSV")
    print(f"    [3] Per row — use the CSV's action column (monitor / unmonitor / skip)")
    choice = input("  Your choice [1]: ").strip() or "1"
    if choice not in ("1", "2", "3"):
        print(f"{YELLOW}Please choose 1, 2 or 3 — returning to menu.{RESET}")
        return
    mode, verb = {"1": ("monitored", "now monitored"), "2": ("not_monitored", "no longer monitored"),
                  "3": ("apply", "updated")}[choice]

    _show_repos_csv_example(mode)
    csv_path = _ask_csv_path(_repos_format(mode))
    if not csv_path:
        return
    cols = _csv_columns(csv_path)
    kwargs = {"integration_ids": _pick_git_integration(teams_api.client)}
    if mode != "not_monitored":
        if "state" in cols:
            kwargs["skip_failing"] = input("  Skip rows whose 'state' column is 'failing'? [y/N]: "
                                           ).strip().lower() in ("y", "yes")
        if cols & set(toolkit_repos.TEAM_COLS):
            print(f"  {DIM}Team column found — repos will also be added to those teams' git scope.{RESET}")
        raw = input("  Only monitor repos pushed in the last N days? (Enter = no filter): ").strip()
        if raw:
            if not raw.isdigit():
                print(f"  {RED}✗ Must be a number of days — cancelled.{RESET}")
                return
            kwargs["pushed_since"] = f"{int(raw)}d"
    _run_repo_csv(teams_api, csv_path, mode, verb, **kwargs)


def _do_repo_team_assign(teams_api: TeamsAPI, **_):
    """Add monitored repos to teams' git scope from a CSV (repo + team columns)."""
    _show_repos_csv_example("assign")
    csv_path = _ask_csv_path(csv_formats.REPOS_ASSIGN)
    if not csv_path:
        return
    cols = _csv_columns(csv_path)
    team = None
    if not cols & set(toolkit_repos.TEAM_COLS):
        team = input("  No team column — team to add every repo to: ").strip()
        if not team:
            print(f"{YELLOW}No team entered — returning to menu.{RESET}")
            return
    else:
        team = input("  Team for rows with an empty team cell (Enter to leave them out): ").strip() or None
    _run_repo_csv(teams_api, csv_path, "assign", "assigned",
                  integration_ids=_pick_git_integration(teams_api.client), team=team)


def _do_repo_health(teams_api: TeamsAPI, **_):
    """Read-only repo health report — no changes are made."""
    raw = input("  Days without a push before a monitored repo counts as stale [90]: ").strip()
    if raw and not raw.isdigit():
        print(f"  {RED}✗ Must be a number of days — cancelled.{RESET}")
        return
    stale_days = int(raw or 90)
    output = f"repo_health_{_date.today().isoformat()}.csv"
    print(f"\n{BOLD}Repository health{RESET} {DIM}(read-only){RESET}\n")
    cmd_repos_health(RepositoriesAPI(teams_api.client), IntegrationsAPI(teams_api.client),
                     stale_days=stale_days, output=output)
    print(f"\n  {DIM}To act on it: edit the 'action' column, then choose “Bulk monitor / stop "
          f"monitoring” → [3] Per row, with {output}.{RESET}")


def _do_list_teams(teams_api: TeamsAPI, users_api: UsersAPI, **_):
    print(f"\n{BOLD}Fetching teams from LinearB...{RESET}\n")
    teams = list(teams_api.list())
    if not teams:
        print(f"  {YELLOW}No teams found.{RESET}")
        return
    for line in format_team_tree(teams, team_member_counts(users_api.list())):
        print(f"  {line}")
    print(f"\n  {GREEN}Total: {len(teams)} team(s){RESET}")


def _do_bulk_team_upload(teams_api: TeamsAPI, users_api: UsersAPI, **_):
    _show_team_csv_example()

    csv_path = _ask_csv_path(csv_formats.TEAMS_FLAT)
    if not csv_path:
        return

    print(f"\n{BOLD}Step 1 — Validating CSV...{RESET}\n")
    issues, warnings = _validate_team_csv(csv_path)
    if warnings:
        print(f"  {YELLOW}ℹ {len(warnings)} duplicate row(s) found — they will be auto-skipped:{RESET}")
        for w in warnings:
            print(f"    {DIM}• {w}{RESET}")
    if not _print_validation_result(issues, csv_path):
        return

    joined_at = _prompt_joined_at()

    print(f"\n{BOLD}Step 2 — Dry run (no changes will be made):{RESET}\n")
    cmd_teams_sync_csv(teams_api, users_api, csv_path, dry_run=True,
                       default_joined_at=joined_at)

    print(f"\n{BOLD}Step 3 — Review the output above.{RESET}")
    confirm = input(
        f"  Type {CYAN}yes{RESET} to apply for real, or anything else to cancel: "
    )

    if confirm == "yes":
        print(f"\n{BOLD}Applying...{RESET}\n")
        failed = cmd_teams_sync_csv(teams_api, users_api, csv_path, dry_run=False,
                                    default_joined_at=joined_at)["failed"]
        if failed:
            print(f"\n{YELLOW}⚠ {failed} row(s) not fully applied — see above.{RESET}")
        else:
            print(f"\n{GREEN}✓ Done!{RESET}")
    else:
        print(f"{YELLOW}Cancelled — no changes made.{RESET}")


def _print_delete_result(failed: int) -> None:
    if failed:
        print(f"\n{YELLOW}⚠ {failed} delete(s) failed — see above.{RESET}")
    else:
        print(f"\n{GREEN}✓ Done!{RESET}")


def _do_bulk_user_delete(users_api: UsersAPI, **_):
    _show_user_delete_csv_example()

    csv_path = _ask_csv_path(csv_formats.USERS_DELETE)
    if not csv_path:
        return

    print(f"\n{BOLD}Step 1 — Validating CSV...{RESET}\n")
    issues, warnings = _validate_user_delete_csv(csv_path)
    if warnings:
        dupes = len(warnings)
        print(f"  {YELLOW}ℹ {dupes} duplicate email(s) found — they will be auto-deduplicated:{RESET}")
        for w in warnings:
            print(f"    {DIM}• {w}{RESET}")
    if not _print_validation_result(issues, csv_path):
        return

    print(f"\n{BOLD}Step 2 — Dry run (no changes will be made):{RESET}\n")
    cmd_users_delete_by_csv(users_api, csv_path, dry_run=True)

    print(f"\n{BOLD}Step 3 — Review the output above.{RESET}")
    confirm = input(
        f"  Type {CYAN}yes{RESET} to permanently delete these users, or anything else to cancel: "
    )

    if confirm == "yes":
        print(f"\n{BOLD}Deleting...{RESET}\n")
        _print_delete_result(cmd_users_delete_by_csv(users_api, csv_path, dry_run=False)["failed"])
    else:
        print(f"{YELLOW}Cancelled — no changes made.{RESET}")


def _show_hierarchical_csv_example():
    _show_csv_format(csv_formats.TEAMS_HIERARCHY)


def _do_hierarchical_team_upload(teams_api: TeamsAPI, users_api: UsersAPI, **_):
    _show_hierarchical_csv_example()

    csv_path = _ask_csv_path(csv_formats.TEAMS_HIERARCHY)
    if not csv_path:
        return

    level_cols = _prompt_list(
        "Hierarchy columns, outermost first (comma-separated, e.g. org,department,team), "
        "or Enter for group1, group2, ... + team"
    ) or None
    direct = input(
        "  Put members of teams that have sub-teams on a '<Team> (Direct)' sub-team? [y/N]: "
    ).strip().lower() == "y"
    in_place = input(
        "  Leave existing teams where they are (don't move them to match the CSV)? [y/N]: "
    ).strip().lower() == "y"
    full_org = not in_place and input(
        "  Does this CSV cover your whole org? Teams in its top column will be moved "
        "to the top level. Answer N for a partial file. [y/N]: "
    ).strip().lower() == "y"
    options = dict(level_cols=level_cols, direct=direct, in_place=in_place, full_org=full_org)

    joined_at = _prompt_joined_at()

    print(f"\n{BOLD}Step 1 — Dry run (no changes will be made):{RESET}\n")
    try:
        cmd_teams_sync_hierarchical_csv(teams_api, users_api, csv_path, dry_run=True,
                                        default_joined_at=joined_at, **options)
    except HierarchyInputError as e:
        print(f"{RED}{e}{RESET}")
        return

    print(f"\n{BOLD}Step 2 — Review the hierarchy and memberships above.{RESET}")
    confirm = input(
        f"  Type {CYAN}yes{RESET} to apply for real, or anything else to cancel: "
    ).strip().lower()

    if confirm == "yes":
        print(f"\n{BOLD}Applying...{RESET}\n")
        summary = cmd_teams_sync_hierarchical_csv(teams_api, users_api, csv_path, dry_run=False,
                                                  default_joined_at=joined_at, **options)
        if summary["failed"]:
            print(f"\n{YELLOW}⚠ {summary['failed']} change(s) failed — see log above. Safe to re-run.{RESET}")
        else:
            print(f"\n{GREEN}✓ Done!{RESET}")
    else:
        print(f"{YELLOW}Cancelled — no changes made.{RESET}")


def _show_team_delete_csv_example():
    _show_csv_format(csv_formats.TEAMS_DELETE)


def _extract_team_names_from_csv(csv_path: str) -> tuple[list[str], str]:
    """
    Read team names from a CSV. Two modes:
      - Mapping CSV (has 'email' column): extract unique values from the 'team' column.
      - Simple CSV: use 'name' or 'team' column directly (one team per row).

    Returns (team_names, mode) where mode is 'mapping' or 'simple'.
    """
    from linearb_ops import read_csv
    rows = read_csv(csv_path)
    if not rows:
        return [], "simple"

    cols = set(rows[0].keys())

    # Mapping CSV: has email + team columns — user-team assignment format
    if "email" in cols and "team" in cols:
        teams = list(dict.fromkeys(
            r["team"].strip() for r in rows if r.get("team", "").strip()
        ))
        return teams, "mapping"

    # Simple CSV: one team name per row
    col = "name" if "name" in cols else ("team" if "team" in cols else None)
    if not col:
        return [], "simple"
    teams = list(dict.fromkeys(
        r[col].strip() for r in rows if r.get(col, "").strip()
    ))
    return teams, "simple"


def _do_bulk_team_delete(teams_api: TeamsAPI, **_):
    _show_team_delete_csv_example()

    csv_path = _ask_csv_path(csv_formats.TEAMS_DELETE)
    if not csv_path:
        return

    team_names, mode = _extract_team_names_from_csv(csv_path)
    if not team_names:
        print(f"{RED}No team names found in CSV — nothing to do.{RESET}")
        return

    if mode == "mapping":
        print(f"\n  {CYAN}ℹ Detected user-team mapping CSV — extracting unique team names.{RESET}")

    print(f"\n  {BOLD}Teams to delete ({len(team_names)}):{RESET}")
    for name in team_names:
        print(f"    • {name}")

    print(f"\n{BOLD}Step 1 — Dry run (no changes will be made):{RESET}\n")
    for name in team_names:
        team = teams_api.find_by_name(name)
        if team:
            print(f"  WOULD DELETE: '{name}' (id={team['id']})")
        else:
            print(f"  {YELLOW}⚠ Not found: '{name}'{RESET}")

    print(f"\n{BOLD}Step 2 — Review the output above.{RESET}")
    confirm = input(
        f"  Type {CYAN}yes{RESET} to permanently delete these teams, or anything else to cancel: "
    ).strip().lower()

    if confirm == "yes":
        print(f"\n{BOLD}Deleting...{RESET}\n")
        failed = 0
        for name in team_names:
            team = teams_api.find_by_name(name)
            if not team:
                print(f"  {YELLOW}⚠ Not found: '{name}' — skipping{RESET}")
                continue
            try:
                teams_api.delete(team["id"])
                print(f"  {GREEN}✓ Deleted: '{name}'{RESET}")
            except Exception as e:
                if is_undeletable_team(e):
                    print(f"  {YELLOW}⚠ Skipped '{name}' — synced or unsupported team type{RESET}")
                else:
                    failed += 1
                    print(f"  {RED}✗ Failed '{name}': {e}{RESET}")
        _print_delete_result(failed)
    else:
        print(f"{YELLOW}Cancelled — no changes made.{RESET}")


def _do_create_team(teams_api: TeamsAPI, **_):
    print(f"\n{BOLD}Create a new team{RESET}\n")

    name = input("  Team name (3–100 chars, must start with a letter): ").strip()
    if not name:
        print(f"{YELLOW}Name is required — returning to menu.{RESET}")
        return

    initials = input("  Initials (1–3 chars, optional — press Enter to skip): ").strip() or None

    print(f"\n  Choose a colour:")
    for i, c in enumerate(RANDOM_COLORS, 1):
        print(f"    [{i}] {c}")
    print(f"    [c] Enter a custom hex colour (e.g. #3B48B3)")
    print(f"    [Enter] Pick one randomly")

    color_input = input("\n  Your choice: ").strip().lower()
    if color_input == "c":
        color = input("  Enter hex colour: ").strip() or random.choice(RANDOM_COLORS)
    elif color_input.isdigit() and 1 <= int(color_input) <= len(RANDOM_COLORS):
        color = RANDOM_COLORS[int(color_input) - 1]
    else:
        color = random.choice(RANDOM_COLORS)

    payload = {"name": name, "color": color}
    if initials:
        payload["initials"] = initials

    print(f"\n  Will create: {CYAN}{payload}{RESET}")
    confirm = input("  Type yes to confirm, anything else to cancel: ").strip().lower()

    if confirm == "yes":
        try:
            teams_api.create_and_wait([payload])
            print(f"\n{GREEN}✓ Team '{name}' created successfully!{RESET}")
        except JobPendingError:
            raise       # not a failure: the menu loop shows it as still running
        except Exception as e:
            print(f"\n{RED}✗ Failed to create team: {e}{RESET}")
    else:
        print(f"{YELLOW}Cancelled — no changes made.{RESET}")


# ── Survey readiness ─────────────────────────────────────────────────────────

def _do_enable_survey(teams_api: TeamsAPI, users_api: UsersAPI, **_):
    """
    Survey readiness check and auto-fix for a team.

    LinearB surveys require every team member to be a platform user
    with at minimum the 'basic' role. This option:
      1. Finds the team in LinearB
      2. Audits every member's role
      3. Offers to update any member who doesn't qualify to 'basic'
    """
    print(f"""
{BOLD}Enable Survey for a Team{RESET}
{DIM}LinearB surveys require all team members to be platform users
with at least the 'basic' role (basic / viewer / editor / admin all qualify).

This wizard will:
  1. Find your team in LinearB
  2. Check every member's role
  3. Offer to fix anyone who doesn't qualify (set role → basic){RESET}
""")

    # Show available teams so the user can pick one by name
    print(f"{BOLD}Fetching available teams...{RESET}\n")
    try:
        all_teams = list(teams_api.list())
        if all_teams:
            counts = team_member_counts(users_api.list())
            for t in all_teams:
                print(
                    f"  {CYAN}{t['name']:<35}{RESET}"
                    f"{DIM}id={t['id']:<8} members={counts.get(t['id'], 0)}{RESET}"
                )
            print()
        else:
            print(f"  {YELLOW}No teams found in this org.{RESET}\n")
    except Exception as e:
        print(f"  {YELLOW}⚠ Could not fetch team list: {e}{RESET}\n")

    team_name = input("  Enter team name: ").strip()
    if not team_name:
        print(f"{YELLOW}No name entered — returning to menu.{RESET}")
        return

    print(f"\n{BOLD}Looking up team '{team_name}'...{RESET}")
    team = teams_api.find_by_name(team_name)
    if not team:
        print(f"\n{RED}✗ Team '{team_name}' not found in LinearB.{RESET}")
        print(f"  {DIM}Please create the team first before enabling survey.{RESET}")
        print(f"  {DIM}Use option [8] to create a single team, or [4]/[5] for bulk upload.{RESET}")
        return

    team_id   = team["id"]
    print(f"  {GREEN}✓ Found: {team['name']} (id={team_id}){RESET}")

    # ── Check for child teams ─────────────────────────────────────────────────
    # GET /api/v2/teams returns the parent as a numeric "parent_id", not
    # "parent_team" (that field name is only accepted on create/update
    # payloads) — compare against team_id directly. Fall back to "parent_team"
    # (dict or string) in case the API ever returns it directly.
    def _is_child_team(t):
        if t.get("parent_id") == team_id:
            return True
        raw_parent = t.get("parent_team")
        if isinstance(raw_parent, dict):
            return (raw_parent.get("name") or "").lower() == team["name"].lower()
        if isinstance(raw_parent, str):
            return raw_parent.lower() == team["name"].lower()
        return False

    child_teams = [t for t in all_teams if _is_child_team(t)]

    # Decide which teams to audit
    teams_to_audit = [team]   # default: just the selected team

    if child_teams:
        print(f"\n  {CYAN}ℹ '{team['name']}' is a parent group with {len(child_teams)} child team(s):{RESET}")
        for ct in child_teams:
            print(f"    • {ct['name']}")
        print(f"\n  Scope of survey readiness check:")
        print(f"  [1] '{team['name']}' group only (direct members)")
        print(f"  [2] Full hierarchy — '{team['name']}' + all child teams {DIM}(recommended){RESET}")
        scope = input("\n  Your choice [1/2]: ").strip()
        if scope == "2":
            teams_to_audit = [team] + child_teams
            print(f"\n  {DIM}Will check: {', '.join(t['name'] for t in teams_to_audit)}{RESET}")
        else:
            print(f"\n  {DIM}Checking '{team['name']}' direct members only.{RESET}")

    # ── Fetch members from all teams in scope ─────────────────────────────────
    print(f"\n{BOLD}Fetching team members...{RESET}")
    members_by_team = {}   # team_name → list of member dicts
    for t in teams_to_audit:
        try:
            resp = teams_api.get_members(t["id"])
        except Exception as e:
            print(f"  {RED}✗ Could not fetch members for '{t['name']}': {e}{RESET}")
            members_by_team[t["name"]] = []
            continue
        if isinstance(resp, list):
            members_by_team[t["name"]] = resp
        else:
            members_by_team[t["name"]] = (
                resp.get("items") or resp.get("members") or resp.get("data") or []
            )
        print(f"  {t['name']}: {len(members_by_team[t['name']])} member(s)")

    # Flatten to a single deduplicated list (keyed by email)
    seen_emails = {}
    for t_name, mlist in members_by_team.items():
        for m in mlist:
            email = (m.get("email") or "").strip().lower()
            key   = email if email else f"__noemail_{m.get('id', id(m))}"
            if key not in seen_emails:
                seen_emails[key] = {**m, "_source_team": t_name}

    members = list(seen_emails.values())

    if not members:
        print(f"  {YELLOW}⚠ No members found in the selected scope.{RESET}")
        print(f"  {DIM}Add members to the team(s) first, then run this check again.{RESET}")
        return

    print(f"\n  Total unique member(s): {len(members)}\n")

    # ── Audit each member's role ──────────────────────────────────────────────
    ready      = []   # already has a qualifying role
    needs_fix  = []   # role is missing or below basic
    no_email   = []   # git contributor accounts — no email, cannot be platform users

    for m in members:
        email = (m.get("email") or "").strip()
        name  = (m.get("name") or m.get("display_name") or "Unknown").strip()
        uid   = m.get("id")
        role  = _get_member_role(m)

        if not email:
            no_email.append({"name": name, "id": uid})
            continue

        if role in _SURVEY_ROLES:
            ready.append({"name": name, "email": email, "id": uid, "role": role})
        else:
            needs_fix.append({"name": name, "email": email, "id": uid,
                               "role": role or "none"})

    # ── Print audit report ────────────────────────────────────────────────────
    print(f"{BOLD}Role audit — {team['name']}{RESET}\n")

    multi_team = len(teams_to_audit) > 1

    if ready:
        print(f"  {GREEN}✓ Survey-ready ({len(ready)}):{RESET}")
        for u in ready:
            src = f" [{u.get('_source_team','')}]" if multi_team else ""
            print(f"    {DIM}{u['name']:<30} {u['email']:<35} role={u['role']}{src}{RESET}")

    if needs_fix:
        print(f"\n  {YELLOW}⚠  Needs role update ({len(needs_fix)}) — will be set to 'basic':{RESET}")
        for u in needs_fix:
            src = f" [{u.get('_source_team','')}]" if multi_team else ""
            print(f"    {u['name']:<30} {u['email']:<35} current={u['role']}{src}")

    if no_email:
        print(f"\n  {DIM}ℹ  Skipped ({len(no_email)}) — git contributor accounts (no email address){RESET}")
        for u in no_email:
            print(f"    {DIM}{u['name']}{RESET}")

    if not needs_fix:
        print(f"\n{GREEN}✓ All eligible members already have a qualifying role.{RESET}")
        print(f"  {DIM}Team '{team['name']}' is ready to enable surveys in LinearB.{RESET}")
        if no_email:
            print(f"  {DIM}({len(no_email)} git contributor account(s) skipped — they have no email){RESET}")
        return

    # ── Confirm and fix ───────────────────────────────────────────────────────
    print(f"\n{BOLD}Step 1 — Review the output above.{RESET}")
    print(f"  {len(needs_fix)} user(s) will have their role updated to 'basic'.")
    confirm = input(
        f"\n  Type {CYAN}yes{RESET} to update roles, or anything else to cancel: "
    ).strip().lower()

    if confirm != "yes":
        print(f"{YELLOW}Cancelled — no changes made.{RESET}")
        return

    print(f"\n{BOLD}Updating roles...{RESET}\n")
    fixed  = 0
    failed = 0
    for u in needs_fix:
        uid = u["id"]

        # If member data had no id, look the user up by email
        if uid is None:
            found = users_api.find_by_email(u["email"])
            if found:
                uid = found.get("id")
        if uid is None:
            print(f"  {RED}✗ Cannot resolve id for {u['email']} — skipping{RESET}")
            failed += 1
            continue

        try:
            users_api.update(uid, permission={"role": "basic"})
            print(f"  {GREEN}✓ Updated: {u['name']} ({u['email']}) → basic{RESET}")
            fixed += 1
        except Exception as e:
            print(f"  {RED}✗ Failed:  {u['name']} ({u['email']}): {e}{RESET}")
            failed += 1

    print(f"\n{GREEN}✓ Done! {fixed} user(s) updated to 'basic' role.{RESET}")
    if failed:
        print(f"  {RED}{failed} update(s) failed — see above.{RESET}")
    print(f"  {DIM}Team '{team['name']}' is now ready to enable surveys in LinearB.{RESET}")


# ── Flow migration ───────────────────────────────────────────────────────────

def _write_migration_report(path: str, workspace: str, joined_at: str, result: MigrationResult) -> None:
    """Write the full timestamped wizard migration report CSV (Improvement 8)."""
    import csv as _csv
    from datetime import datetime as _dt

    v = result.verification
    teams_ok    = v.teams_ok if v else 0
    teams_total = teams_ok + len(v.teams_missing if v else [])
    verify_str  = f"{teams_ok}/{teams_total} teams confirmed" if v else "skipped"

    with open(path, "w", newline="", encoding="utf-8") as f:
        w = _csv.writer(f)

        # ── Summary ──────────────────────────────────────────────────────────
        w.writerow(["# Migration Report"])
        w.writerow(["# Timestamp", _dt.now().strftime("%Y-%m-%d %H:%M:%S")])
        w.writerow(["# Flow workspace", workspace])
        w.writerow(["# Teams created", len(result.teams_created),
                    "skipped", len(result.teams_skipped),
                    "failed", sum(1 for e in result.failures if e[0] == "team")])
        w.writerow(["# Users created", len(result.users_created),
                    "failed", sum(1 for e in result.failures if e[0] == "user")])
        w.writerow(["# Memberships failed", sum(1 for e in result.failures if e[0] == "membership")])
        w.writerow(["# Joined-at date", joined_at])
        w.writerow(["# Verification", verify_str])
        w.writerow([])

        # ── Teams ─────────────────────────────────────────────────────────────
        w.writerow(["## TEAMS"])
        w.writerow(["name", "action"])
        for name in result.teams_created:
            w.writerow([name, "created"])
        for name in result.teams_skipped:
            w.writerow([name, "skipped — already exists"])
        w.writerow([])

        # ── Users ─────────────────────────────────────────────────────────────
        w.writerow(["## USERS"])
        w.writerow(["email", "action"])
        for email in result.users_created:
            w.writerow([email, "created"])
        w.writerow([])

        # ── Failures ─────────────────────────────────────────────────────────
        w.writerow(["## FAILURES"])
        w.writerow(["entity_type", "name", "reason"])
        for entity_type, name, reason in result.failures:
            w.writerow([entity_type, name, reason])
        w.writerow([])

        # ── Verification ──────────────────────────────────────────────────────
        w.writerow(["## VERIFICATION"])
        w.writerow(["teams_expected", "teams_confirmed", "teams_missing"])
        if v:
            w.writerow([teams_total, v.teams_ok,
                        "; ".join(v.teams_missing) if v.teams_missing else ""])
        else:
            w.writerow(["n/a", "n/a", "verification not run"])


def _do_flow_migrate(teams_api: TeamsAPI, users_api: UsersAPI, **_):
    """
    Migrate teams, users, and memberships from Flow (Appfire) into LinearB.

    Features:
      1. Flow credential persistence (.env)
      2. Upfront connection test with team/user counts
      3. joined_at prompt
      4. Logger suppression (ANSI dry-run only visible output)
      5. LinearB before/after snapshot
      6. Progress callback during load
      7. Post-migration verification display
      8. Full timestamped migration report CSV
      9. Failure summary panel
    """
    import csv as _csv
    import logging as _logging
    from datetime import datetime as _dt

    print(f"""
{BOLD}Migrate from Flow (Appfire) to LinearB{RESET}
{DIM}Pulls teams, users, and team memberships from a Flow workspace
and creates the equivalent structure in LinearB.

What gets migrated:
  • Teams — full hierarchy preserved
  • Users — email-addressable accounts only
  • Team memberships

What is NOT migrated:
  • Hidden teams (you can choose to skip them below)
  • Users with no email address (SSO-only accounts)
  • Membership role (contributor/manager) — LinearB has no equivalent

{CYAN}ℹ Get your Flow API key from: Flow → Settings → API Keys{RESET}
""")

    # ── Improvement 1: Load saved Flow credentials ────────────────────────────
    env_file       = _load_env_file()
    saved_workspace = env_file.get("FLOW_WORKSPACE", "")
    saved_flow_key  = env_file.get("FLOW_API_KEY", "")

    if saved_workspace:
        print(f"  {DIM}Saved workspace: {saved_workspace}{RESET}")
        raw_ws = input(f"  Flow workspace (Enter to keep [{saved_workspace}], or type new): ").strip()
        workspace = raw_ws or saved_workspace
    else:
        workspace = input("  Flow workspace ID (e.g. 'mycompany' from mycompany.appfireflow.com): ").strip()
    if not workspace:
        print(f"{YELLOW}Workspace is required — returning to menu.{RESET}")
        return

    if saved_flow_key:
        print(f"  {DIM}Saved Flow API key found.{RESET}")
        raw_key = getpass.getpass("  Flow API key (Enter to keep saved, or type new, input hidden): ").strip()
        flow_key = raw_key or saved_flow_key
    else:
        flow_key = getpass.getpass("  Flow API key (input hidden): ").strip()
    if not flow_key:
        print(f"{YELLOW}API key is required — returning to menu.{RESET}")
        return

    # ── Improvement 2: Upfront connection test ────────────────────────────────
    print(f"\n  {DIM}Testing Flow connection...{RESET}")
    try:
        _flow_client = FlowClient(workspace=workspace, api_key=flow_key)
        flow_team_count, flow_user_count = _flow_client.get_counts()
        print(f"  {GREEN}✓ Connected to Flow workspace '{workspace}' — "
              f"{flow_team_count} teams, {flow_user_count} users found.{RESET}")
    except FlowAuthError as e:
        print(f"\n{RED}✗ Flow authentication failed: {e}{RESET}")
        print(f"  {DIM}Check your workspace ID and API key.{RESET}")
        if saved_flow_key and flow_key == saved_flow_key:
            _save_env_vars({"FLOW_API_KEY": ""})
            print(f"  {YELLOW}Cleared invalid saved API key from .env.{RESET}")
        return
    except Exception as e:
        print(f"\n{RED}✗ Could not connect to Flow: {e}{RESET}")
        return

    # Credentials verified — persist them
    _save_env_vars({"FLOW_WORKSPACE": workspace, "FLOW_API_KEY": flow_key})

    # ── Remaining prompts ─────────────────────────────────────────────────────
    skip_input  = input("  Skip hidden teams? [Y/n]: ").strip().lower()
    skip_hidden = skip_input != "n"

    # ── Improvement 3: joined_at prompt ──────────────────────────────────────
    joined_at = _prompt_joined_at()

    lb_api_key  = teams_api.client.session.headers.get("x-api-key", "")
    output_path = "flow_migration_log.csv"

    # ── Improvement 5: LinearB snapshot (before) ──────────────────────────────
    try:
        lb_teams_data = teams_api.client.get("/api/v2/teams", params={"page_size": 1, "offset": 0})
        lb_users_data = teams_api.client.get("/api/v1/users", params={"page_size": 1, "offset": 0,
                                                                        "search_by_field": "email"})
        lb_team_count_before = lb_teams_data.get("total", 0)
        lb_user_count_before = lb_users_data.get("total", 0)
    except Exception:
        lb_team_count_before = lb_user_count_before = 0

    # ── Step 1: Dry run ───────────────────────────────────────────────────────
    # Improvement 4: suppress logger noise during wizard run so only our styled
    # output is visible. Must be restored in finally — including on exception.
    root_logger = _logging.getLogger()
    prev_level  = root_logger.level
    root_logger.setLevel(_logging.WARNING)

    print(f"\n{BOLD}Step 1 — Running dry run...{RESET}\n")
    dry_result: MigrationResult | None = None
    try:
        dry_result = _run_flow_migration(
            workspace       = workspace,
            flow_api_key    = flow_key,
            linearb_api_key = lb_api_key,
            dry_run         = True,
            skip_hidden     = skip_hidden,
            output_path     = output_path,
            joined_at       = joined_at,
        )
    except FlowAuthError as e:
        print(f"\n{RED}✗ Flow authentication failed: {e}{RESET}")
        print(f"  {DIM}Check your workspace ID and API key.{RESET}")
        return
    except ValueError as e:
        print(f"\n{RED}✗ Validation error: {e}{RESET}")
        return
    finally:
        root_logger.setLevel(prev_level)

    # ── Improvement 5: Before/after snapshot ─────────────────────────────────
    if dry_result:
        teams_after = lb_team_count_before + len(dry_result.teams_created)
        users_after = lb_user_count_before + len(dry_result.users_created)
        print(
            f"\n  {CYAN}LinearB currently:{RESET}  {lb_team_count_before} teams, "
            f"{lb_user_count_before} users"
        )
        print(
            f"  {GREEN}After migration:{RESET}    {teams_after} teams, {users_after} users"
        )

    # ── Step 2: Confirm ───────────────────────────────────────────────────────
    print(f"\n{BOLD}Step 2 — Review the dry-run output above.{RESET}")
    confirm = input(
        f"  Type {CYAN}yes{RESET} to apply for real, or anything else to cancel: "
    ).strip().lower()

    if confirm != "yes":
        print(f"{YELLOW}Cancelled — no changes made.{RESET}")
        return

    # ── Step 3: Apply ─────────────────────────────────────────────────────────
    print(f"\n{BOLD}Migrating...{RESET}\n")

    root_logger.setLevel(_logging.WARNING)
    result: MigrationResult | None = None
    try:
        result = _run_flow_migration(
            workspace        = workspace,
            flow_api_key     = flow_key,
            linearb_api_key  = lb_api_key,
            dry_run          = False,
            skip_hidden      = skip_hidden,
            output_path      = output_path,
            joined_at        = joined_at,
            # Improvement 6: progress callback
            progress_callback=lambda msg: print(f"  {DIM}{msg.strip()}{RESET}"),
        )
    except FlowAuthError as e:
        print(f"\n{RED}✗ Flow authentication failed mid-migration: {e}{RESET}")
        return
    except Exception as e:
        print(f"\n{RED}✗ Migration failed: {e}{RESET}")
        logger.debug("Exception detail:", exc_info=True)
        return
    finally:
        root_logger.setLevel(prev_level)

    print(f"\n{GREEN}{BOLD}✓ Migration complete!{RESET}")

    # ── Improvement 7: Verification display ──────────────────────────────────
    if result and result.verification:
        v = result.verification
        if not v.teams_missing:
            print(f"  {GREEN}✓ Verification: {v.teams_ok}/{v.teams_ok} teams confirmed in LinearB.{RESET}")
        else:
            print(f"  {YELLOW}⚠ Verification: {v.teams_ok} confirmed, "
                  f"{len(v.teams_missing)} missing:{RESET}")
            for name in v.teams_missing[:10]:
                print(f"      {RED}✗ {name}{RESET}")
            if len(v.teams_missing) > 10:
                print(f"      {DIM}… and {len(v.teams_missing) - 10} more (see report){RESET}")

    # ── Improvement 9: Failure summary panel ─────────────────────────────────
    if result and result.failures:
        print(f"\n{YELLOW}{BOLD}⚠ {len(result.failures)} operation(s) failed:{RESET}")
        for entity_type, name, reason in result.failures:
            print(f"  {RED}[WARN] {entity_type} '{name}': {reason}{RESET}")

    # ── Improvement 8: Full timestamped migration report ─────────────────────
    if result:
        timestamp   = _dt.now().strftime("%Y%m%d_%H%M%S")
        report_path = f"flow_migration_{timestamp}.csv"
        _write_migration_report(report_path, workspace, joined_at, result)
        print(f"\n  {DIM}CLI audit log (memberships):  {output_path}{RESET}")
        print(f"  {DIM}Full migration report:        {report_path}{RESET}")


# ── Startup connection status ─────────────────────────────────────────────────

def _startup_status(client, cfg: dict) -> bool:
    """
    Show a one-line connection status after the banner.
    Uses 2 lightweight API calls (page_size=1) to get totals from the
    response's 'total' field — no full pagination needed.

    Returns True if connected, False if the token is invalid.
    """
    from linearb.client import LinearBClient as _LC

    stored_org_id = (
        os.environ.get("LINEARB_ORG_ID")
        or cfg.get("linearb_org_id", "")
        or ""
    ).strip()

    try:
        # One call for teams total + one call for users total + org_id
        teams_data = client.get("/api/v2/teams", params={"page_size": 1, "offset": 0})
        total_teams = teams_data.get("total", "?")

        users_data = client.get("/api/v1/users", params={"page_size": 1, "offset": 0,
                                                          "search_by_field": "email"})
        total_users = users_data.get("total", "?")
        actual_org  = str((users_data.get("items") or [{}])[0].get("organization_id", "")).strip()

    except Exception as e:
        print(f"  {RED}✗ Could not connect to LinearB: {e}{RESET}")
        print(f"  {DIM}Check your API key in .env or run: python wizard.py --check{RESET}\n")
        return False

    # Org ID display + mismatch warning
    if actual_org:
        if stored_org_id and stored_org_id != actual_org:
            org_display = f"{RED}Org: {actual_org} ⚠ (config has {stored_org_id}){RESET}"
        else:
            org_display = f"Org: {actual_org}"
    else:
        org_display = "Org: unknown"

    print(
        f"  {GREEN}✓ Connected{RESET}  │  {org_display}  │  "
        f"Teams: {total_teams}  │  Users: {total_users}\n"
    )
    return True


# ── Main menu ─────────────────────────────────────────────────────────────────

def _print_banner():
    print(f"""
{BOLD}{CYAN}╔══════════════════════════════════════════╗
║       LinearB API Toolkit Wizard         ║
╚══════════════════════════════════════════╝{RESET}
Guided setup for common LinearB operations.
{DIM}Credentials are saved to .env (gitignored) after first entry.{RESET}
""")


def main():
    parser = argparse.ArgumentParser(
        description="LinearB API Toolkit Wizard",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--check", action="store_true",
        help="Run a health check (verify API connection) and exit",
    )
    add_config_argument(parser)
    args = parser.parse_args()

    global CONFIG_PATH
    CONFIG_PATH = args.config

    _print_banner()

    # Load config and ensure credentials are present
    cfg = _load_config()
    cfg = _ensure_credentials(cfg)
    register_config_secrets(cfg)

    api_key   = cfg["linearb_api_key"]
    client    = LinearBClient(api_key, rate_limit_per_min=(cfg.get("linearb") or {}).get("rate_limit_per_min"))
    teams_api = TeamsAPI(client)
    users_api = UsersAPI(client)

    # Always show startup connection status (fast — 2 API calls)
    if not _startup_status(client, cfg):
        sys.exit(1)

    if args.check:
        _do_health_check(teams_api=teams_api, users_api=users_api)
        return

    # Menu definition — label + handler
    menu = [
        ("Health check  (verify API connection)",          _do_health_check),
        ("List all teams",                                 _do_list_teams),
        ("Bulk create users via CSV",                      _do_bulk_user_create),
        ("Bulk upload teams via CSV",                      _do_bulk_team_upload),
        ("Bulk upload teams with hierarchy via CSV",       _do_hierarchical_team_upload),
        ("Bulk delete teams via CSV",                      _do_bulk_team_delete),
        ("Bulk delete users via CSV",                      _do_bulk_user_delete),
        ("Create a single team",                           _do_create_team),
        ("Enable survey for a team",                       _do_enable_survey),
        ("Migrate from Flow (Appfire)",                    _do_flow_migrate),
        ("Backdate team membership join dates",            _do_backdate_memberships),
        ("Reconcile users with a CSV  (merged identities)", _do_user_reconcile),
        ("Set primary identities by source",               _do_set_primary_identities),
        ("Remove non-company team members",                _do_prune_members),
        ("Export teams to CSV  (migrate to another org)",  _do_export_teams),
        ("Bulk monitor / stop monitoring git repos via CSV", _do_bulk_repo_monitor),
        ("Assign git repositories to teams via CSV",       _do_repo_team_assign),
        ("Git repository health report",                   _do_repo_health),
    ]

    while True:
        print(f"\n{BOLD}What would you like to do?{RESET}\n")
        for i, (label, _) in enumerate(menu, 1):
            print(f"  [{i}] {label}")
        print(f"  [q] Quit\n")

        choice = input("  Enter your choice: ").strip().lower()

        if choice == "q":
            print(f"\n{DIM}Goodbye!{RESET}\n")
            break

        if not choice.isdigit() or not (1 <= int(choice) <= len(menu)):
            print(f"{YELLOW}Please enter a number between 1 and {len(menu)}, or q to quit.{RESET}")
            continue

        _, handler = menu[int(choice) - 1]
        print()

        try:
            handler(teams_api=teams_api, users_api=users_api)
        except KeyboardInterrupt:
            print(f"\n{YELLOW}Interrupted — returning to menu.{RESET}")
        except JobPendingError as e:
            print(f"\n{YELLOW}⚠ {e}{RESET}")
        except Exception as e:
            print(f"\n{RED}Unexpected error: {e}{RESET}")
            logger.debug("Exception detail:", exc_info=True)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print(f"\n\n{DIM}Exited.{RESET}\n")
        sys.exit(0)
