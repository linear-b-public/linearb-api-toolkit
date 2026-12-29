"""
csv_formats.py
──────────────
One description per wizard CSV: its columns, an example and the rules a customer
needs. The wizard renders it as a "CSV format" screen and can save it as a sample
file to fill in, so the screen and the sample always agree.

Pure: no API calls. `render()` returns text; `write_sample()` writes a CSV.
"""

from __future__ import annotations

import csv
import shutil
import textwrap
from dataclasses import dataclass


@dataclass(frozen=True)
class Column:
    name: str
    required: bool
    desc: str
    # (value, label) pairs listed under the description, e.g. accepted repo forms
    forms: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class CsvFormat:
    slug: str                                  # sample file: sample_<slug>.csv
    title: str                                 # "monitor repositories"
    columns: tuple[Column, ...]
    rows: tuple[tuple[str, ...], ...]          # example rows, same order as columns
    notes: tuple[str, ...] = ()
    intro: str = ""                            # one line under the title
    extra_title: str = ""                      # optional preformatted section (e.g. the resulting tree)
    extra: tuple[str, ...] = ()

    @property
    def header(self) -> list[str]:
        return [c.name for c in self.columns]

    @property
    def sample_name(self) -> str:
        return f"sample_{self.slug}.csv"


# ── Styling ───────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Style:
    bold: str = ""
    dim: str = ""
    cyan: str = ""
    yellow: str = ""
    reset: str = ""


PLAIN = Style()


def width() -> int:
    """Terminal width, kept between 64 and 100 so lines stay readable."""
    return max(64, min(100, shutil.get_terminal_size((80, 24)).columns))


def _wrap(text: str, w: int, first: str, rest: str) -> list[str]:
    return textwrap.wrap(text, width=w, initial_indent=first, subsequent_indent=rest,
                         break_on_hyphens=False) or [first.rstrip()]


def render(fmt: CsvFormat, s: Style = PLAIN, w: int | None = None) -> str:
    """The CSV format screen: Columns, Example, (extra), Good to know."""
    w = w or width()
    out: list[str] = [""]
    head = f"── CSV format: {fmt.title} "
    out.append(f"  {s.bold}{head}{s.reset}{s.dim}{'─' * max(3, w - 2 - len(head))}{s.reset}")
    if fmt.intro:
        out += [f"  {s.dim}{line}{s.reset}" for line in _wrap(fmt.intro, w - 2, "", "")]
    out.append("")

    # Columns: name, required/optional, description (wrapped), then any accepted forms
    out.append(f"  {s.bold}Columns{s.reset}")
    name_w = max(len(c.name) for c in fmt.columns)
    pad = " " * (4 + name_w + 3 + len("required") + 3)
    for c in fmt.columns:
        tag = f"{s.yellow}required{s.reset}" if c.required else f"{s.dim}optional{s.reset}"
        lines = _wrap(c.desc, w, pad, pad)
        out.append(f"    {s.cyan}{c.name:<{name_w}}{s.reset}   {tag}   {lines[0].lstrip()}")
        out += lines[1:]
        if c.forms:
            val_w = max(len(v) for v, _ in c.forms)
            lab_w = max(len(label) for _, label in c.forms)
            # Under the description when it fits, else pulled left so narrow terminals don't wrap
            ind = pad + "  " if len(pad) + 2 + val_w + 3 + lab_w <= w else " " * 6
            out += [f"{ind}{v:<{val_w}}   {s.dim}{label}{s.reset}" for v, label in c.forms]
    out.append("")

    # Example: an aligned table (the sample file holds the real CSV text)
    out.append(f"  {s.bold}Example{s.reset}")
    table = [fmt.header] + [list(r) for r in fmt.rows]
    widths = [max(len(row[i]) for row in table) for i in range(len(fmt.header))]
    out.append(("    " + "  ".join(f"{s.cyan}{h:<{widths[i]}}{s.reset}"
                                   for i, h in enumerate(fmt.header))).rstrip())
    out.append(f"    {s.dim}{'  '.join('─' * wd for wd in widths)}{s.reset}")
    for r in fmt.rows:
        out.append(("    " + "  ".join(f"{v:<{widths[i]}}" for i, v in enumerate(r))).rstrip())
    out.append("")

    if fmt.extra:
        out.append(f"  {s.bold}{fmt.extra_title}{s.reset}")
        out += [f"    {s.dim}{line}{s.reset}" for line in fmt.extra]
        out.append("")

    if fmt.notes:
        out.append(f"  {s.bold}Good to know{s.reset}")
        for n in fmt.notes:
            out += _wrap(n, w, "    • ", "      ")
        out.append("")
    return "\n".join(out)


def write_sample(fmt: CsvFormat, path: str) -> None:
    """Header + example rows, ready to open in Excel / Sheets and fill in."""
    with open(path, "w", newline="", encoding="utf-8") as f:
        wr = csv.writer(f)
        wr.writerow(fmt.header)
        wr.writerows(fmt.rows)


# ── The formats ───────────────────────────────────────────────────────────────

USERS_CREATE = CsvFormat(
    slug="users_create", title="create users",
    columns=(Column("name", True, "Full name."),
             Column("email", True, "Work email. Used to find users who already exist."),
             Column("role", False, "viewer, editor, admin or basic. Blank = viewer.")),
    rows=(("Alice Smith", "alice@company.com", "editor"),
          ("Bob Jones", "bob@company.com", "")),
    notes=("Users already in LinearB are skipped, so it's safe to re-run.",
           "Extra columns (team, group1, …) are ignored, so a team upload CSV works as is."),
)

TEAMS_FLAT = CsvFormat(
    slug="teams", title="upload teams",
    intro="One row per person per team. Someone in two teams appears on two rows.",
    columns=(Column("name", True, "Full name. The user is created if they don't exist yet."),
             Column("email", True, "Work email. Used to match the user."),
             Column("team", True, "Team to add them to. Created if it doesn't exist yet."),
             Column("joined_at", False, "When they joined the team, YYYY-MM-DD. "
                                        "Blank = the date you're asked for, or one year ago.")),
    rows=(("Alice Smith", "alice@company.com", "Backend", "2024-01-15"),
          ("Bob Jones", "bob@company.com", "Backend", ""),
          ("Bob Jones", "bob@company.com", "Platform", "")),
    notes=("Existing users, teams and memberships are left as they are. Nothing is removed.",),
)

TEAMS_HIERARCHY = CsvFormat(
    slug="teams_hierarchy", title="upload teams with hierarchy",
    intro="Each row places one person (or just a set of teams) in the org tree.",
    columns=(Column("name", True, "Full name. Blank on a row that only defines teams."),
             Column("email", True, "Work email. Blank on a row that only defines teams."),
             Column("group1", True, "Top level, e.g. the company or a division."),
             Column("group2", False, "Level under group1. Add group3, group4, … for deeper trees."),
             Column("team", False, "Lowest level. Blank = the person goes on their deepest group."),
             Column("joined_at", False, "When they joined, YYYY-MM-DD. Blank = the date you're "
                                        "asked for, or one year ago.")),
    rows=(("Alice Smith", "alice@company.com", "Company", "Engineering", "Backend", ""),
          ("Bob Jones", "bob@company.com", "Company", "Engineering", "", ""),
          ("Carol White", "carol@company.com", "Company", "Revenue", "Sales", "2024-03-01"),
          ("", "", "Company", "Engineering", "Platform", "")),
    extra_title="Result",
    extra=("Company",
           "├── Engineering          ← Bob",
           "│   ├── Backend          ← Alice",
           "│   └── Platform         (no members yet)",
           "└── Revenue",
           "    └── Sales            ← Carol"),
    notes=("Headers aren't case-sensitive. Your own column names work too "
           "(e.g. org,department,team) — you'll be asked for them.",
           "Parents are created before their children. A team name is one team wherever it "
           "appears; listed under two parents, the first wins (with a warning).",
           "Existing teams and users are never duplicated. Teams under the wrong parent are "
           "moved, unless you choose to leave them in place."),
)

TEAMS_DELETE = CsvFormat(
    slug="teams_delete", title="delete teams",
    columns=(Column("name", True, "Name of a team to delete."),),
    rows=(("Backend",), ("Frontend",)),
    notes=("A team upload CSV (name,email,team) works too — each team in its team column "
           "is deleted once.",
           "Teams not found, and synced or externally managed teams, are skipped.",
           "Members are not deleted — they stay in LinearB."),
)

USERS_DELETE = CsvFormat(
    slug="users_delete", title="delete users",
    columns=(Column("email", True, "Email of a user to delete."),),
    rows=(("alice@company.com",), ("bob@company.com",)),
    notes=("Extra columns are ignored, so a team upload CSV works as is. "
           "Duplicate emails are deleted once.",
           "Emails not found in LinearB are skipped with a warning."),
)

USERS_RECONCILE = CsvFormat(
    slug="users_reconcile", title="reconcile users",
    columns=(Column("name", True, "Full name as it should appear in LinearB."),
             Column("email", True, "Work email.")),
    rows=(("Alice Smith", "alice@company.com"), ("Bob Jones", "bob@company.com")),
    notes=("Any team CSV works — extra columns are ignored.",
           "Emails are matched against each user's primary email and every merged identity "
           "(git, Jira, …).",
           "Users split across several accounts must be merged in the LinearB UI (the API "
           "can't merge); wrongly merged users can be split here."),
)

_REPO_FORMS = (("https://github.com/acme/api.git", "URL"),
               ("git@github.com:acme/api.git", "SSH URL"),
               ("acme/api", "org/repo"),
               ("acme/svc-*", "pattern"),
               ("api", "name (only if unique)"))
_REPO_NOTES = ("Only repos LinearB has already discovered can be used. "
               "Anything it can't find is listed in the report.",
               "Headers aren't case-sensitive, and extra columns are ignored.",
               "Using LinearB repo ids? Put them in a column named id.")
_TEAMS_DESC = ("Team(s) to add the repo to — separate several with a semicolon, e.g. "
               "Frontend;Platform. Teams must already exist; nothing is removed from them.")


def _repo_col(verb: str) -> Column:
    return Column("repo", True, f"The repository to {verb}, in any of these forms:", _REPO_FORMS)


REPOS_MONITOR = CsvFormat(
    slug="repos_monitor", title="monitor repositories",
    columns=(_repo_col("monitor"), Column("team", False, _TEAMS_DESC)),
    rows=(("https://github.com/acme/api-gateway.git", "Backend"),
          ("acme/web-app", "Frontend;Platform"),
          ("acme/svc-*", "")),
    notes=_REPO_NOTES,
)

REPOS_UNMONITOR = CsvFormat(
    slug="repos_unmonitor", title="stop monitoring repositories",
    columns=(_repo_col("stop monitoring"),),
    rows=(("https://github.com/acme/old-service.git",), ("acme/legacy-*",)),
    notes=_REPO_NOTES + ("A team column is ignored here — team scopes aren't changed.",),
)

REPOS_APPLY = CsvFormat(
    slug="repos_apply", title="monitor or stop, per row",
    columns=(_repo_col("change"),
             Column("action", True, "monitor, unmonitor or skip. The state column of a "
                                    "`repos list` or `repos health` export works too."),
             Column("team", False, _TEAMS_DESC)),
    rows=(("https://github.com/acme/api-gateway.git", "monitor", "Backend"),
          ("acme/web-app", "monitor", "Frontend;Platform"),
          ("acme/old-service", "unmonitor", "")),
    notes=_REPO_NOTES + ("Stops run before starts, so a full repo quota frees up first.",),
)

REPOS_ASSIGN = CsvFormat(
    slug="repos_assign", title="assign repositories to teams",
    columns=(_repo_col("assign"), Column("team", True, _TEAMS_DESC)),
    rows=(("https://github.com/acme/api-gateway.git", "Backend"),
          ("acme/web-app", "Frontend;Platform")),
    notes=("Only monitored repos can be in a team's scope; others are listed in the report.",
           "Headers aren't case-sensitive, and extra columns are ignored.",
           "Using LinearB repo ids? Put them in a column named id."),
)

ALL = (USERS_CREATE, TEAMS_FLAT, TEAMS_HIERARCHY, TEAMS_DELETE, USERS_DELETE,
       USERS_RECONCILE, REPOS_MONITOR, REPOS_UNMONITOR, REPOS_APPLY, REPOS_ASSIGN)
