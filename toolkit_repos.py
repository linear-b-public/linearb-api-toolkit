"""
toolkit_repos.py — reading repo CSVs, matching rows to LinearB repos, and planning changes.

Pure functions (no API calls) shared by `linearb_ops.py repos …` and the wizard.

Accepted CSV
────────────
Headers are matched case-insensitively and ignoring spaces/dashes ("Repository URL",
"repo-url" and "repo_url" are the same). Any ONE identifier column is enough; when a
row has several, the most precise wins:

  id, repo_id, repository_id              LinearB repo id (from `repos list --output`)
  provider_id, provider_repo_id           the repo's id at GitHub / GitLab / …
  url, http_url, clone_url, ssh_url, …    any URL form: https, ssh, scp-style, Azure DevOps
  full_name, repo_full_name, …            org/repo or group/subgroup/repo — wildcards allowed
  name, repo, repository, repo_name, …    bare name — matched only if exactly one repo has it

Values are classified by shape, so "acme/api" in a `repo` column is treated as a full
name and "github.com/acme/api" as a URL. A file without a header row (one repo per
line, e.g. a .txt list) also works. Lines starting with '#' are comments.

Optional columns: action / desired_state (monitor | unmonitor | skip), team / teams
(several separated by ';' or '|'), integration (id or name), state (from an export).
An id or provider_id that is not found falls through to the next identifier, so an
export from ANOTHER org (whose ids mean nothing here) still matches by URL.
"""

from __future__ import annotations

import csv
import fnmatch
import re
from datetime import datetime, timedelta, timezone

# ── Columns ───────────────────────────────────────────────────────────────────

ID_COLS = ("id", "repo_id", "repository_id", "linearb_id", "linearb_repo_id")
PROVIDER_ID_COLS = ("provider_id", "provider_repo_id")
URL_COLS = ("http_url", "url", "repository_url", "repo_url", "clone_url", "ssh_url",
            "git_url", "html_url", "web_url", "link")
FULL_NAME_COLS = ("full_name", "repo_full_name", "repository_full_name", "path_with_namespace")
NAME_COLS = ("name", "repo", "repository", "repo_name", "repository_name")
ACTION_COLS = ("action", "desired_state")
TEAM_COLS = ("team", "teams", "team_name", "team_names")
INTEGRATION_COLS = ("integration", "integration_id", "integration_name")
STATE_COL = "state"

IDENTIFIER_COLS = ID_COLS + PROVIDER_ID_COLS + URL_COLS + FULL_NAME_COLS + NAME_COLS
KNOWN_COLS = set(IDENTIFIER_COLS + ACTION_COLS + TEAM_COLS + INTEGRATION_COLS + (STATE_COL,))
# Titles a headerless one-column list may start with (normalized)
LIST_TITLES = {"repositories", "repos", "repository_list", "repo_list", "git_repositories",
               "git_repos", "repository_urls", "repo_urls", "urls"}

MONITORED = "monitored"
NOT_MONITORED = "not_monitored"
SKIP = "skip"
MONITORED_STATES = ("monitored", "failing")           # failing = monitored but erroring
UNMONITORED_STATES = ("not_monitored", "discovered")

_ACTIONS = {
    MONITORED: ("monitor", "monitored", "active", "failing", "add", "on", "yes", "y", "true", "1"),
    NOT_MONITORED: ("unmonitor", "not_monitored", "notmonitored", "stop", "stop_monitoring",
                    "remove", "inactive", "off", "no", "n", "false", "0"),
    SKIP: ("skip", "ignore", "none", "discovered", "keep"),
}
_ACTION_LOOKUP = {alias: action for action, aliases in _ACTIONS.items() for alias in aliases}

# Friendly hints for PATCH /api/v1/git/repositories rejection codes
REJECTION_HINTS = {
    "duplicate_repository": "listed twice in one call — safe to re-run",
    "repository_not_found": "no longer exists in LinearB — refresh with `repos list`",
    "integration_not_available": "its git integration is disconnected or failing — check Settings > Git / Health Center",
    "backfill_in_progress": "history is still loading — retry later",
    "never_monitored": "was never monitored, so there is nothing to stop",
    "state_changed": "its state changed while applying — re-run",
    "write_failed": "LinearB could not save the change — retry; contact support if it persists",
}


def norm_header(h: str | None) -> str:
    return re.sub(r"[^a-z0-9]+", "_", (h or "").strip().lower()).strip("_")


_URL_USERINFO = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)[^/@\s]+@")


def redact(value) -> str:
    """Drop the user:password/token part of any scheme URL in `value`, for logs and reports.
    'https://user:tok@github.com/acme/api' → 'https://github.com/acme/api'. scp-style
    'git@github.com:acme/api' is left alone ('git' is a login name, not a secret)."""
    return _URL_USERINFO.sub(r"\1", "" if value is None else str(value))


def parse_action(value: str | None) -> str | None:
    """'Monitor', 'not monitored', 'yes', … → monitored | not_monitored | skip. '' → None. Unknown → ValueError."""
    if not (value or "").strip():
        return None
    v = norm_header(value)
    if v in _ACTION_LOOKUP:
        return _ACTION_LOOKUP[v]
    raise ValueError(f"unknown action {value!r} (use monitor, unmonitor or skip)")


def split_teams(value: str | None) -> list[str]:
    return [t.strip() for t in re.split(r"[;|]", value or "") if t.strip()]


def parse_since(value: str | None, today: datetime = None) -> datetime | None:
    """'90d', '12w', '6m' or 'YYYY-MM-DD' → aware UTC datetime. None/'' → None."""
    if not value:
        return None
    v = value.strip().lower()
    now = today or datetime.now(timezone.utc)
    m = re.fullmatch(r"(\d+)\s*([dwm])", v)
    if m:
        n, unit = int(m.group(1)), m.group(2)
        return now - timedelta(days=n * {"d": 1, "w": 7, "m": 30}[unit])
    try:
        return datetime.strptime(v, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError:
        raise ValueError(f"invalid date {value!r} — use YYYY-MM-DD or a span like 90d / 12w / 6m")


def parse_timestamp(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


# ── URL canonicalization ──────────────────────────────────────────────────────

_SCHEME = re.compile(r"^[a-z][a-z0-9+.-]*://")
_SCP = re.compile(r"^[^/\s@]+@([^/\s:]+):(?!\d+/)(.+)$")      # git@host:org/repo(.git)


def _is_gitlab(host: str, gitlab_hosts=()) -> bool:
    return host == "gitlab.com" or host.startswith("gitlab.") or host in gitlab_hosts


def canonical_url(url: str | None, gitlab_hosts=()) -> str:
    """
    Reduce any repo URL to 'host/path' so CSV and LinearB URLs compare equal:
      https://github.com/Acme/API.git, git@github.com:acme/api.git,
      ssh://git@github.com:22/acme/api, https://user@github.com/acme/api/tree/main
        → github.com/acme/api
      git@ssh.dev.azure.com:v3/org/proj/repo, https://org.visualstudio.com/proj/_git/repo,
      https://org@dev.azure.com/org/proj/_git/repo
        → dev.azure.com/org/proj/_git/repo
    """
    u = (url or "").strip().lower()
    if not u:
        return ""
    m = _SCP.match(u)
    if m and not _SCHEME.match(u):
        host, path = m.group(1), m.group(2)
    else:
        u = _SCHEME.sub("", u).split("?", 1)[0].split("#", 1)[0]
        hostport, _, path = u.partition("/")
        host = hostport.rsplit("@", 1)[-1]
        host = host.split(":", 1)[0] if not host.startswith("[") else host
    if host.startswith("www."):
        host = host[4:]
    path = path.strip("/")
    if path.endswith(".git"):
        path = path[:-4].rstrip("/")

    # Azure DevOps: ssh v3 and legacy visualstudio.com forms → dev.azure.com/org/proj/_git/repo
    if host == "ssh.dev.azure.com" and path.startswith("v3/"):
        parts = path[3:].split("/")
        if len(parts) == 3:
            host, path = "dev.azure.com", f"{parts[0]}/{parts[1]}/_git/{parts[2]}"
    m = re.fullmatch(r"([a-z0-9-]+)\.visualstudio\.com", host)
    if m:
        p = path[len("defaultcollection/"):] if path.startswith("defaultcollection/") else path
        host, path = "dev.azure.com", f"{m.group(1)}/{p}"

    # Bitbucket Server, with or without a context path (e.g. /bitbucket/…):
    # [ctx/]scm/proj/repo and [ctx/]projects/PROJ/repos/repo/browse → proj/repo (matches ssh://host:7999/proj/repo)
    # Not on GitLab, where scm/ or projects/ can be ordinary group names (acme/scm/platform/api).
    if not _is_gitlab(host, gitlab_hosts):
        m = re.match(r"(?:.*/)?projects/([^/]+)/repos/([^/]+)", path)
        if m:
            path = f"{m.group(1)}/{m.group(2)}"
        else:
            m = re.match(r"(?:.*/)?scm/([^/]+/[^/]+)$", path)
            if m:
                path = m.group(1)

    # Browser URLs → repo root
    if "/-/" in f"/{path}/":                               # GitLab: group/repo/-/tree/main
        path = f"/{path}/".split("/-/", 1)[0].strip("/")
    if host in ("github.com", "bitbucket.org") or host.startswith("github."):
        path = "/".join(path.split("/")[:2])
    return f"{host}/{path}" if path else host


# Path segments that start the browser part of a repo URL (…/acme/api/tree/main)
BROWSER_SEGMENTS = {"tree", "blob", "raw", "blame", "commit", "commits", "pull", "pulls", "merge_requests",
                    "issues", "actions", "releases", "tags", "branches", "compare", "wiki", "settings",
                    "src", "browse", "pipelines", "projects"}


def resolve_url_key(key: str, known) -> str:
    """
    A canonical URL that isn't a known repo but starts with one, followed by a browser
    segment (e.g. GitHub Enterprise on a custom domain: git.acme.com/acme/api/tree/main),
    resolves to that repo's key. Only known repo roots are used, so GitLab subgroups are
    never cut. Otherwise the key is returned unchanged.
    """
    if not key or key in known:
        return key
    parts = key.split("/")
    for i in range(len(parts) - 1, 1, -1):
        if parts[i] in BROWSER_SEGMENTS and "/".join(parts[:i]) in known:
            return "/".join(parts[:i])
    return key


def full_name_aliases(key: str) -> list[str]:
    """Path forms a user may type for a repo: 'acme/api'; for Azure DevOps also 'org/proj/repo' and 'proj/repo'."""
    _, _, path = key.partition("/")
    if not path:
        return []
    out = [path]
    if "/_git/" in path:
        flat = path.replace("/_git/", "/")
        out.append(flat)
        parts = flat.split("/")
        if len(parts) == 3:
            out.append(f"{parts[1]}/{parts[2]}")
    return out


# ── Reading the CSV ───────────────────────────────────────────────────────────

def read_repo_csv(path: str) -> list[dict]:
    """
    Read a repo list. Returns rows as dicts keyed by normalized header, each with '_line'
    (1-based file line). A file whose first row has no known column is read as a
    headerless one-column list. Raises ValueError for a multi-column file with no
    recognizable header.
    """
    with open(path, newline="", encoding="utf-8-sig") as f:
        raw = list(csv.reader(f))
    lines = [(i + 1, r) for i, r in enumerate(raw)
             if any((c or "").strip() for c in r) and not (r[0] or "").strip().startswith("#")]
    if not lines:
        return []

    header = [norm_header(c) for c in lines[0][1]]
    if any(h in KNOWN_COLS for h in header):
        rows = []
        for n, r in lines[1:]:
            row = {h: (r[j] if j < len(r) else "").strip() for j, h in enumerate(header) if h}
            row["_line"] = n
            rows.append(row)
        return rows

    width = max(len([c for c in r if (c or "").strip()]) for _, r in lines)
    if width > 1:
        raise ValueError(
            f"{path}: no recognizable column in the header ({', '.join(redact(c) for c in lines[0][1] if c)}). "
            "Use one of: url / http_url, full_name (org/repo), name, id")

    rows = [{"repo": next(c for c in r if (c or "").strip()).strip(), "_line": n} for n, r in lines]
    # A one-column list may start with a title ("Repositories"). Drop only such a known
    # title — a bare repo name like "api" on the first line is a repo, not a header.
    if len(rows) > 1 and norm_header(rows[0]["repo"]) in LIST_TITLES:
        rows = rows[1:]
    return rows


def has_identifier(rows: list[dict]) -> bool:
    return any(any((row.get(c) or "").strip() for c in IDENTIFIER_COLS) for row in rows)


# ── Matching ──────────────────────────────────────────────────────────────────

class RepoIndex:
    """Lookup tables over LinearB repos (from GET /api/v1/git/repositories)."""

    def __init__(self, repos: list[dict]):
        self.repos = repos
        self.by_id: dict[int, dict] = {}
        self.by_provider_id: dict[str, list[dict]] = {}
        self.by_url: dict[str, list[dict]] = {}
        self.by_full: dict[str, list[dict]] = {}
        self.by_name: dict[str, list[dict]] = {}
        self.hosts: set[str] = set()
        self.keys: dict[int, str] = {}
        self.integration_ids: set[int] = set()
        # Self-hosted GitLab on any domain: known from the repos' provider
        self.gitlab_hosts: set[str] = {
            canonical_url(r.get("http_url")).split("/", 1)[0]
            for r in repos if "gitlab" in str(r.get("provider") or "").lower() and r.get("http_url")}
        for r in repos:
            if r.get("integration_id") is not None:
                self.integration_ids.add(int(r["integration_id"]))
            rid = r.get("id")
            if rid is not None:
                self.by_id[int(rid)] = r
            if r.get("provider_id"):
                self.by_provider_id.setdefault(str(r["provider_id"]).strip().lower(), []).append(r)
            key = canonical_url(r.get("http_url"), self.gitlab_hosts)
            if key:
                self.keys[int(rid)] = key
                self.hosts.add(key.split("/", 1)[0])
                self.by_url.setdefault(key, []).append(r)
                for alias in full_name_aliases(key):
                    self.by_full.setdefault(alias, []).append(r)
            self.by_name.setdefault((r.get("name") or "").strip().lower(), []).append(r)

    def full_names(self, repo: dict) -> list[str]:
        return full_name_aliases(self.keys.get(int(repo["id"]), ""))

    def classify(self, value: str) -> str:
        """url | full_name | name, by the value's shape."""
        v = value.strip().lower()
        if _SCHEME.match(v) or _SCP.match(v):
            return "url"
        first = v.split("/", 1)[0]
        first = first[4:] if first.startswith("www.") else first
        if "/" in v and (first in self.hosts or re.fullmatch(r"[a-z0-9-]+(\.[a-z0-9-]+)*\.(com|org|net|io)(:\d+)?", first)):
            return "url"
        return "full_name" if "/" in v else "name"


def _is_glob(v: str) -> bool:
    return any(ch in v for ch in "*?[")


def _first(row: dict, cols) -> str:
    return next(((row.get(c) or "").strip() for c in cols if (row.get(c) or "").strip()), "")


def match_row(row: dict, index: RepoIndex, integrations_by_name: dict | None = None) -> dict | None:
    """
    Resolve one CSV row. Returns None for a row with no identifier, else
      {"input", "repos": [...], "matched_by", "problem": None | not_visible | ambiguous |
       conflict | unknown_integration, "detail"}
    `input` and `detail` have URL credentials removed (they go to logs and reports).
    """
    m = _match_row(row, index, integrations_by_name)
    if m is not None:
        m["input"], m["detail"] = redact(m["input"]), redact(m["detail"])
    return m


def _match_row(row: dict, index: RepoIndex, integrations_by_name: dict | None = None) -> dict | None:
    integ_raw = _first(row, INTEGRATION_COLS)
    integ_id = None
    note = ""
    if integ_raw:
        if integ_raw.isdigit():
            integ_id = int(integ_raw)
            # Only the org's own integration list can say an id is foreign. Without it (or if
            # the id is there, even with no repos listed) the id keeps scoping the row.
            if integrations_by_name is not None and integ_id not in set(integrations_by_name.values()):
                # An id from another org's export: it can't scope anything here, so match without it
                note = f"integration {integ_id} isn't in this org — matched without it"
                integ_id = None
        else:
            integ_id = (integrations_by_name or {}).get(integ_raw.lower())
            if integ_id is None:
                return {"input": integ_raw, "repos": [], "matched_by": "", "problem": "unknown_integration",
                        "detail": f"no git integration named {integ_raw!r} — see `repos integrations`"}

    def scoped(hits):
        return [h for h in hits if integ_id is None or h.get("integration_id") == integ_id]

    ident = _first(row, URL_COLS) or _first(row, FULL_NAME_COLS) or _first(row, NAME_COLS)
    kind = index.classify(ident) if ident else None
    url_key = resolve_url_key(canonical_url(ident, index.gitlab_hosts), index.by_url) if kind == "url" else ""

    # 1. LinearB id — exact; a miss falls through (ids from another org mean nothing here)
    rid = _first(row, ID_COLS)
    if rid.isdigit() and int(rid) in index.by_id:
        repo = index.by_id[int(rid)]
        if integ_id is not None and repo.get("integration_id") != integ_id:
            return {"input": rid, "repos": [], "matched_by": "id", "problem": "conflict",
                    "detail": f"id {rid} belongs to integration {repo.get('integration_id')}, "
                              f"but the row says integration {integ_raw}"}
        if url_key and index.keys.get(int(rid)) != url_key:
            return {"input": rid, "repos": [], "matched_by": "id", "problem": "conflict",
                    "detail": f"id {rid} is {repo.get('http_url')} but the row's URL is {ident}"}
        return {"input": rid, "repos": [repo], "matched_by": "id", "problem": None, "detail": note}

    # 2. provider id — exact, unique within the integration scope
    pid = _first(row, PROVIDER_ID_COLS)
    if pid:
        hits = scoped(index.by_provider_id.get(pid.lower(), []))
        if len(hits) == 1:
            if url_key and index.keys.get(int(hits[0]["id"])) != url_key:
                return {"input": pid, "repos": [], "matched_by": "provider_id", "problem": "conflict",
                        "detail": f"provider id {pid} is {hits[0].get('http_url')} but the row's URL is {ident}"}
            return {"input": pid, "repos": hits, "matched_by": "provider_id", "problem": None, "detail": note}
        if len(hits) > 1 and not ident:
            return {"input": pid, "repos": [], "matched_by": "provider_id", "problem": "ambiguous",
                    "detail": f"provider id seen under {len(hits)} integrations — "
                              "add an integration column or --integration-id"}

    if not ident:
        label = rid or pid
        if not label:
            return None
        return {"input": label, "repos": [], "matched_by": "", "problem": "not_visible",
                "detail": "id not found in this org's repositories"}

    if kind == "url":
        hits = scoped(index.by_url.get(url_key, []))
        by = "url"
    elif kind == "full_name":
        v = ident.strip().strip("/").lower()
        if v.endswith(".git"):
            v = v[:-4]
        if _is_glob(v):
            hits = scoped([r for r in index.repos if any(fnmatch.fnmatchcase(a, v) for a in index.full_names(r))])
            by = "pattern"
        else:
            hits = scoped(index.by_full.get(v, []))
            by = "full_name"
    else:
        v = ident.strip().lower()
        if _is_glob(v):
            hits = scoped([r for r in index.repos if fnmatch.fnmatchcase((r.get("name") or "").lower(), v)])
            by = "pattern"
        else:
            hits = scoped(index.by_name.get(v, []))
            by = "name"

    if not hits:
        detail = ("pattern matched no repository" if by == "pattern" else
                  "not discovered by the git integration (no access, or deleted in the provider)")
        return {"input": ident, "repos": [], "matched_by": by, "problem": "not_visible", "detail": detail}
    if by == "pattern":
        dup: dict[str, list] = {}
        for h in hits:
            dup.setdefault(index.keys.get(int(h["id"])) or f"id:{h['id']}", []).append(h)
        twice = sorted(k for k, v in dup.items() if len(v) > 1)
        if twice:
            more = f" (+{len(twice) - 3} more)" if len(twice) > 3 else ""
            return {"input": ident, "repos": [], "matched_by": by, "problem": "ambiguous",
                    "detail": f"several integrations see {', '.join(twice[:3])}{more} — "
                              "add an integration column or --integration-id"}
    if len(hits) > 1 and by != "pattern":
        hint = {"name": "add the org (org/repo) or the URL",
                "full_name": "several integrations see this repo — add an integration column or --integration-id",
                "url": "several integrations see this repo — add an integration column or --integration-id"}[by]
        return {"input": ident, "repos": [], "matched_by": by, "problem": "ambiguous",
                "detail": f"matches {len(hits)} repositories — {hint}"}
    return {"input": ident, "repos": hits, "matched_by": by, "problem": None, "detail": note}


# ── Planning ──────────────────────────────────────────────────────────────────

def plan_repos(
    rows: list[dict],
    repos: list[dict],
    target: str | None = None,
    use_action_column: bool = False,
    default_action: str = MONITORED,
    skip_failing: bool = False,
    limit: int | None = None,
    pushed_since: datetime | None = None,
    integrations_by_name: dict | None = None,
    default_team: str | None = None,
) -> dict:
    """
    Plan state changes (and team assignments) for CSV rows. No API calls.

    target            monitored | not_monitored | None (None = assign-only, no state change)
    use_action_column per-row action/desired_state (or export 'state') overrides target;
                      rows without one get default_action
    pushed_since      when monitoring, skip repos with no push since this date
    limit             change at most N repos (rows past it get status 'limit')

    Returns a dict whose `entries` has one item per (row, matched repo) — the report —
    plus `todo` (repos to change), `targets` {repo_id: state} and per-outcome lists.
    """
    index = RepoIndex(repos)
    plan = {"entries": [], "todo": [], "targets": {}, "already": [], "missing": [], "ambiguous": [],
            "conflicts": [], "invalid": [], "stale": [], "skipped": 0, "skipped_failing": 0,
            "limited": 0, "csv_total": 0}
    by_repo: dict[int, list[dict]] = {}

    def entry(row, match, repo, desired, status, reason="", teams=()):
        e = {"line": row.get("_line", ""), "input": redact(match["input"]) if match else "",
             "matched_by": match["matched_by"] if match else "", "repo": repo,
             "state_before": (repo or {}).get("state", ""), "action": desired or "",
             "status": status, "reason": redact(reason), "teams": list(teams), "team_status": "",
             "team_results": {}}
        plan["entries"].append(e)
        return e

    for row in rows:
        if skip_failing and (row.get(STATE_COL) or "").strip().lower() == "failing":
            plan["skipped_failing"] += 1
            entry(row, {"input": _first(row, IDENTIFIER_COLS), "matched_by": ""}, None, "", "skipped",
                  "state is failing in the CSV (--skip-failing)")
            continue

        desired = target
        if use_action_column:
            raw = _first(row, ACTION_COLS) or (row.get(STATE_COL) or "")
            try:
                desired = parse_action(raw) or default_action
            except ValueError as e:
                plan["invalid"].append(redact(_first(row, IDENTIFIER_COLS)) or f"line {row.get('_line')}")
                entry(row, {"input": _first(row, IDENTIFIER_COLS), "matched_by": ""}, None, "", "invalid", str(e))
                continue
        if desired == SKIP:
            plan["skipped"] += 1
            entry(row, {"input": _first(row, IDENTIFIER_COLS), "matched_by": ""}, None, SKIP, "skipped",
                  "action is skip")
            continue

        match = match_row(row, index, integrations_by_name)
        if match is None:                           # a non-blank row with no repo value in it
            plan["invalid"].append(f"line {row.get('_line')}")
            entry(row, None, None, desired, "invalid",
                  "no repository value in this row (url, full_name, name or id)")
            continue
        plan["csv_total"] += 1
        if match["problem"]:
            bucket = {"not_visible": "missing", "ambiguous": "ambiguous", "conflict": "conflicts",
                      "unknown_integration": "invalid"}[match["problem"]]
            plan[bucket].append(match["input"])
            entry(row, match, None, desired, match["problem"], match["detail"])
            continue

        teams = split_teams(_first(row, TEAM_COLS)) or ([default_team] if default_team else [])
        for repo in match["repos"]:
            rid = int(repo["id"])
            state = repo.get("state")
            if desired is None:
                e = entry(row, match, repo, None, "assign_only", "", teams)
            elif desired == MONITORED and state in MONITORED_STATES:
                e = entry(row, match, repo, desired, "already", f"already {state}", teams)
            elif desired == NOT_MONITORED and state in UNMONITORED_STATES:
                e = entry(row, match, repo, desired, "already", f"already {state}", teams)
            elif (desired == MONITORED and pushed_since is not None
                  and (parse_timestamp(repo.get("provider_last_pushed_at")) or datetime.min.replace(tzinfo=timezone.utc)) < pushed_since):
                e = entry(row, match, repo, desired, "stale",
                          f"no push since {pushed_since.date()} (last: {repo.get('provider_last_pushed_at') or 'unknown'})", teams)
            else:
                e = entry(row, match, repo, desired, "todo", "", teams)
            if match["detail"]:
                e["reason"] = (e["reason"] + "; " if e["reason"] else "") + match["detail"]
            by_repo.setdefault(rid, []).append(e)

    # One decision per repo: the first row wins; a later row asking for the opposite is a conflict
    seen_todo: set[int] = set()
    for rid, entries in by_repo.items():
        wanted = {e["action"] for e in entries if e["action"]}
        if len(wanted) > 1:
            for e in entries:
                e["status"], e["reason"] = "conflict", "listed with both monitor and unmonitor"
            plan["conflicts"].append(entries[0]["repo"].get("http_url") or str(rid))
            continue
        for i, e in enumerate(entries):
            if i and e["status"] in ("todo", "already", "stale"):
                e["reason"] = (e["reason"] + "; " if e["reason"] else "") + "duplicate row"
            if e["status"] == "todo" and i:
                e["status"] = "duplicate"

    for e in plan["entries"]:
        repo = e["repo"]
        if not repo:
            continue
        rid = int(repo["id"])
        if e["status"] == "todo" and rid not in seen_todo:
            if limit is not None and len(plan["todo"]) >= limit:
                e["status"], e["reason"] = "limit", f"over --limit {limit}"
                plan["limited"] += 1
                continue
            seen_todo.add(rid)
            plan["todo"].append(repo)
            plan["targets"][rid] = e["action"]
        elif e["status"] == "already" and repo not in plan["already"]:
            plan["already"].append(repo)
        elif e["status"] == "stale" and repo not in plan["stale"]:
            plan["stale"].append(repo)
    return plan


def team_assignments(plan: dict, applied_ids: set[int] | None = None) -> dict[str, list[dict]]:
    """
    team name (as written) → entries whose repo will be monitored, so it can join the team's scope.
    A repo qualifies when it is already monitored/failing (and not being unmonitored), or it is
    being monitored now (in applied_ids when given; planned todo in a dry run). Entries whose
    repo can't qualify get team_status 'not_monitored'.
    """
    out: dict[str, list[dict]] = {}
    display: dict[str, str] = {}                        # team names compare case-insensitively; first casing wins
    for e in plan["entries"]:
        if not e["teams"] or not e["repo"]:
            continue
        rid = int(e["repo"]["id"])
        state = e["repo"].get("state")
        target = plan["targets"].get(rid)
        if target == MONITORED:
            ok = rid in applied_ids if applied_ids is not None else True
        elif target == NOT_MONITORED or e["status"] in ("conflict",):
            ok = False
        else:
            ok = state in MONITORED_STATES
        if not ok:
            e["team_status"] = "not_monitored"
            continue
        for t in e["teams"]:
            name = display.setdefault(t.lower(), t)
            out.setdefault(name, []).append(e)
    return out


def team_status(e: dict) -> str:
    """One report cell for every team the row asked for: 'Backend: added; Platform: unknown team'."""
    results = e.get("team_results") or {}
    if results:
        return "; ".join(f"{t}: {r}" for t, r in results.items())
    return e.get("team_status", "")


def write_repo_report(path: str, plan: dict) -> None:
    cols = ["line", "input", "matched_by", "repo_id", "repo_url", "state_before",
            "action", "status", "reason", "teams", "team_status"]
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(cols)
        for e in plan["entries"]:
            repo = e["repo"] or {}
            row = [e["line"], e["input"], e["matched_by"], repo.get("id", ""), repo.get("http_url", ""),
                   e["state_before"], e["action"], e["status"], e["reason"],
                   ";".join(e["teams"]), team_status(e)]
            # Last line of defence: text added after planning (API messages, team errors)
            # must not carry URL credentials into the file either.
            w.writerow([redact(v) for v in row])
