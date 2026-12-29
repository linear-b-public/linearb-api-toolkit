# LinearB API Toolkit

A self-serve toolkit for customers and solution architects to interact with the [LinearB public API](https://docs.linearb.io/api-overview/). Download, configure with your API key, and run — no custom integration work required.

## What it covers

| Capability | Script | Status |
|---|---|---|
| Push metrics from SonarCloud / SonarQube | `run.py` | ✅ Ready |
| Push metrics from Snyk | `run.py` | ✅ Ready |
| Push metrics from Jenkins | `run.py` | ✅ Ready |
| Scheduled metric sync via GitHub Actions | `.github/workflows/` | ✅ Ready |
| Create and manage teams (bulk CSV or config) | `linearb_ops.py` | ✅ Ready |
| Sync users to teams from a CSV | `linearb_ops.py` | ✅ Ready |
| Build or reorganize a team hierarchy from a CSV | `linearb_ops.py` | ✅ Ready |
| Export teams + members to move them to another org | `linearb_ops.py` | ✅ Ready |
| Reconcile merged user identities, set primaries, prune non-company members | `linearb_ops.py` | ✅ Ready |
| Monitor / stop monitoring git repositories in bulk (CSV, list or pattern) | `linearb_ops.py` | ✅ Ready |
| Add repositories to teams' git scope | `linearb_ops.py` | ✅ Ready |
| Git repository health report (failing, stale, unmonitored-but-active) | `linearb_ops.py` | ✅ Ready |
| Guided menu for all of the above, with a CSV format screen and a fill-in sample for every CSV option | `wizard.py` | ✅ Ready |
| Delete teams and users in bulk | `linearb_ops.py` | ✅ Ready |
| Teams API client | `linearb/teams.py` | ✅ Ready |
| Users API client | `linearb/users.py` | ✅ Ready |
| Git repositories, team git scope and integrations API clients | `linearb/repositories.py`, `git_scope.py`, `integrations.py` | ✅ Ready |
| Services API client | `linearb/services.py` | ✅ Ready |
| Deployments API client | `linearb/deployments.py` | ✅ Ready |
| Measurements V2 API client | `linearb/measurements.py` | ✅ Ready |
| Migrate teams + users from Flow (Appfire) | `flow_migrate.py` | ✅ Ready |

### Highlights

| | |
|---|---|
| **Git repositories** | Monitor or stop monitoring repos in bulk from a CSV, a plain list or a pattern (`acme/*`), add them to teams' git scope, and get a health report of failing, stale and active-but-unmonitored repos. Wizard [16]–[18]. |
| **Team hierarchy from the CLI** | `teams sync-hierarchy` with your own column names, `(Direct)` sub-teams, in-place mode and whole-org moves; `teams list --tree`. |
| **Org migration** | `teams export` writes teams, hierarchy, members and join dates to a CSV that `sync-hierarchy --full-org` rebuilds in another org. Wizard [15]. |
| **Merged identities** | Users are matched on every merged git/Jira identity, so syncs never create duplicates. Includes `users reconcile`, `users primary` and `teams prune`. Wizard [12]–[14]. |
| **Backdate join dates** | `teams backdate` moves existing membership dates back in place. Wizard [11]. |
| **Easier CSVs in the wizard** | Every CSV option shows its columns, an example and the rules, and can save a sample CSV for you to fill in. |
| **Enterprise scale** | Retries, rate limiting, full pagination (1,000 users per page), per-customer `--config`, secrets masked in every log. |

Full details: [RELEASE_NOTES.md](RELEASE_NOTES.md).

---

## Getting Started

**Prerequisites:** Python 3.9+, a LinearB API key

```bash
git clone https://github.com/linear-b-public/linearb-api-toolkit.git
cd linearb-api-toolkit
pip install -r requirements.txt
```

Set your credentials as environment variables — keeps secrets out of config files:

```bash
export LINEARB_API_KEY=your_api_key_here
export LINEARB_ORG_ID=your_org_id_here
```

Copy `.env.example` to `.env` for persistent local setup. See the full list of supported variables in `.env.example`.

---

## Execution Modes

Both scripts share the same `--mode` flag and `--dry-run` behaviour.

| Flag | Behaviour |
|---|---|
| `--mode auto` (default) | `config.yaml` is the base; environment variables silently override secrets when present |
| `--mode local` | `config.yaml` only — environment variables are ignored entirely |
| `--mode ci` | Environment variables are required; fails immediately if `LINEARB_API_KEY` is missing |
| `--dry-run` | Prints what would happen without making any write API calls |

Use `--mode ci` in GitHub Actions. Use `--dry-run` before any bulk operation to validate your CSV or config first.

---

## 1 — External Metrics Ingestion (`run.py`)

Pulls code-quality and security metrics from third-party tools and pushes them into LinearB as [external custom metrics](https://docs.linearb.io/api-external-custom-metrics/).

### Supported connectors

| Connector | Metrics pushed |
|---|---|
| **SonarCloud / SonarQube** | Bugs, vulnerabilities, code smells, coverage, security hotspots, duplication, reliability/security/maintainability ratings, lines of code |
| **Snyk** | Issue counts by severity: critical, high, medium, low |
| **Jenkins** | Build success rate, average build duration per job |

### Configuration

Edit `config.yaml` to enable connectors and map source projects to GitHub repo URLs:

```yaml
linearb_api_key: ""        # set via LINEARB_API_KEY env var

connectors:
  sonarqube:
    enabled: true
    url: "https://sonarcloud.io"
    token: ""              # set via SONAR_TOKEN env var
    organization: "your-sonar-org"
    repo_map:
      your-sonar-project-key: "https://github.com/org/repo"

  snyk:
    enabled: false
    token: ""              # set via SNYK_TOKEN env var
    org_id: ""             # set via SNYK_ORG_ID env var
    repo_map:
      "snyk-project-uuid": "https://github.com/org/repo"

  jenkins:
    enabled: false
    url: "https://your-jenkins.example.com"
    user: ""               # set via JENKINS_USER env var
    token: ""              # set via JENKINS_TOKEN env var
    repo_map:
      "jenkins-job-name": "https://github.com/org/repo"
```

### Commands

```bash
# Run all enabled connectors
python run.py

# Run a specific connector only
python run.py --connector sonarqube
python run.py --connector snyk
python run.py --connector jenkins

# Dry run — fetch and transform but do NOT push to LinearB
python run.py --dry-run
python run.py --connector sonarqube --dry-run

# Preview the SonarCloud → LinearB metric mapping before pushing
python preview_mapping.py
python preview_mapping.py --json
```

### Metric naming convention

Metric names encode their unit so LinearB's UI auto-selects the correct aggregation — no manual configuration needed.

| Prefix | Unit in LinearB | Example |
|---|---|---|
| `sonar_issues_` | Issues | `sonar_issues_bugs` |
| `sonar_pct_` | % | `sonar_pct_coverage` |
| `sonar_score_` | Score | `sonar_score_reliability_rating` |
| `sonar_lines_` | Code lines | `sonar_lines_ncloc` |

### Scheduled sync via GitHub Actions

The workflow at `.github/workflows/metrics-sync.yml` can sync metrics on a schedule, and supports manual runs with optional connector filtering and a dry-run toggle.

**Off by default.** Nothing runs on a schedule until you turn it on:

1. Enable your connectors in `config.yaml` and add the secrets below.
2. GitHub → Settings → Secrets and variables → Actions → **Variables** → New repository variable: `METRICS_SYNC_ENABLED` = `true`.

Delete the variable to turn the schedule off again. Once on, it runs daily at 06:00 UTC; edit the `cron` expression in the workflow file to change this.

**Manual trigger:** GitHub → Actions → LinearB Metrics Sync → Run workflow. Works whether or not the schedule is on.

**Required GitHub secrets** (Settings → Secrets and variables → Actions → New repository secret):

| Secret | When required |
|---|---|
| `LINEARB_API_KEY` | Always |
| `LINEARB_ORG_ID` | Always (used for tenant validation) |
| `SONAR_TOKEN` | SonarQube connector enabled |
| `SNYK_TOKEN` | Snyk connector enabled |
| `SNYK_ORG_ID` | Snyk connector enabled |
| `JENKINS_URL` | Jenkins connector enabled |
| `JENKINS_USER` | Jenkins connector enabled |
| `JENKINS_TOKEN` | Jenkins connector enabled |

---

## 2 — LinearB API Operations (`linearb_ops.py`)

Manage LinearB entities directly via the API. All commands support `--dry-run` and `--mode`.

### Teams

#### List teams
```bash
python linearb_ops.py teams list
python linearb_ops.py teams list --search "backend"
python linearb_ops.py teams list --tree       # parent/child hierarchy with member counts
```

> `--tree` counts come from each team's `contributors`, which lists **identities** (a person with a LinearB login plus a GitHub account counts twice). `teams export` counts people, so its numbers can be lower.

#### Create a single team
```bash
python linearb_ops.py teams create --name "Backend"
python linearb_ops.py teams create --name "Backend" --initials BE --color "#3B48B3"
python linearb_ops.py teams create --name "Frontend" --initials FE --color "#E84393" --parent "Engineering"
```

#### Bulk sync teams + users from a CSV

The primary onboarding workflow. One CSV drives the full process: user creation, team creation, and membership assignment — all idempotent and safe to re-run.

```bash
python linearb_ops.py teams sync --csv samples/teams.csv
python linearb_ops.py teams sync --csv samples/teams.csv --dry-run
```

**CSV format** — one row per user-team assignment. A user joining multiple teams appears on multiple rows:

```csv
name,email,team
Alice Jackson,alice.jackson@example.com,Engineering
Alice Jackson,alice.jackson@example.com,Leadership
Nina Smith,nina.smith@example.com,Engineering
Bob Brown,bob.brown@example.com,Product
```

**What the sync does, in order:**
1. Checks which users already exist in LinearB
2. Creates missing users → waits for the async job to complete
3. Updates user names if they have drifted from LinearB's record
4. Refreshes user list to get current IDs (10s settle after async creation)
5. Creates missing teams → waits for the async job to complete
6. Adds users only to teams they are not already a member of
7. Re-queries and verifies all users and memberships

An optional `joined_at` column (YYYY-MM-DD) sets each membership's join date. Rows without one get the wizard's default date, or 365 days before today.

#### Sync a team hierarchy from a CSV

Creates parent/child teams top-down, creates missing users, and adds memberships. Idempotent: existing teams under the wrong parent are moved, teams already in place are left alone, and existing memberships are never removed.

```bash
python linearb_ops.py --dry-run teams sync-hierarchy --csv samples/demo_hierarchy.csv
python linearb_ops.py teams sync-hierarchy --csv samples/demo_hierarchy.csv --joined-at 2025-01-01
python linearb_ops.py teams sync-hierarchy --csv org.csv --level-cols org department team
```

**CSV format** — `group1` is the top of the hierarchy, `team` is the leaf. Empty columns are skipped, and each person goes on their deepest non-empty column (a group or a team):

```csv
name,email,team,group1,group2,group3
Sarah Chen,sarah.chen@acmedemo.com,API Team,Acme Corp,Engineering,Backend
Maya Patel,maya.patel@acmedemo.com,Web Team,Acme Corp,Engineering,Frontend
Dana Lee,dana.lee@acmedemo.com,,Acme Corp,Engineering,
```

| Option | Effect |
|---|---|
| `--level-cols COL ...` | Use your own hierarchy columns, outermost first (e.g. `org department team`) instead of `group1..N` + `team`. An unknown column, or a CSV with no hierarchy column, stops the run before any API call (exit 2). |
| `--direct` | Members of a team that has sub-teams (in the CSV or already in LinearB) go to a `<Team> (Direct)` sub-team instead. The run stops before any change (exit 2) if a generated name is over 100 characters or already belongs to a team under a different parent. Sync never removes members, so turning this on for an org synced without it leaves people on both `X` and `X (Direct)`. |
| `--in-place` | Never move existing teams. Mismatches are logged as "left in place"; missing teams and members are still added. |
| `--full-org` | The CSV covers the whole org: teams in its top column are moved to the top level. Without it, those teams keep their current parent, which is safe for a partial file. All other moves happen either way. |
| `--joined-at YYYY-MM-DD` | Join date for rows without a `joined_at` column (default: 365 days ago). |

- Column headers are case-insensitive. Team names are matched case-insensitively and the first spelling wins.
- A team name is one team wherever it appears. If the CSV lists it under two parents, the first parent is kept and a warning is shown.
- A name repeated in consecutive columns (`Backend,Backend`) counts as one level.
- A row with team columns but no email creates the teams and adds no member.
- Optional columns: `joined_at` (per row) and `extra_emails` (`;`-separated secondary addresses, sent only when a user is created).
- **Moving to the top level:** the API can't clear a team's parent. Top-level teams sit under the org's root container (`All Teams`), so a team the CSV puts at the top is moved under that root. If the org has no single root container, the team is left where it is with a warning.
- A failed write (a team or user the create job rejected, a team move, or a membership add) is logged and the sync continues. The command then exits 1 and reports how many failed.
- The dry run lists memberships on teams and users it would create, marked `[new team]` / `[new user]`.

#### Export teams for an org migration

Read-only. Writes every team, its place in the hierarchy, and its members to a CSV that `sync-hierarchy` can load, so you can rebuild the same teams, users and join dates in another org.

```bash
python linearb_ops.py teams export --csv org.csv
# then, with the target org's API key:
python linearb_ops.py --dry-run teams sync-hierarchy --csv org.csv --full-org
python linearb_ops.py teams sync-hierarchy --csv org.csv --full-org
```

The file has `name,email,joined_at,group1..N`, one row per membership. `group1..N` is the team's path from the top level.

- The root `All Teams` container is left out. Anyone who is a direct member of it is listed in a warning. If the org's single top team has a different name, it's kept as a team and a warning is shown.
- If two LinearB users would be exported under the same email (they'd become one person in the target org), their memberships are skipped and their user ids listed. Merge or fix them in LinearB, then export again.
- With no teams to export, the file is overwritten with a header row only and the command exits 1.
- Each member's primary email is used, or an email from a merged identity if the primary has none. Members with no email (git-only accounts) and deleted memberships are skipped and counted.
- **Not carried over:** team colors and initials, git/PM identity merges, and roles.

#### Sync teams from config.yaml (no CSV)

For smaller or more structured setups, define teams directly in `config.yaml`:

```yaml
teams:
  - name: "Backend"
    initials: "BE"
    color: "#3B48B3"
    members:
      - email: "dev@yourcompany.com"
        joined_at: "2024-01-01"
  - name: "Frontend"
    initials: "FE"
    color: "#E84393"
```

```bash
python linearb_ops.py teams sync
python linearb_ops.py teams sync --dry-run
```

#### Delete teams

```bash
# Single team by ID
python linearb_ops.py teams delete --team-id 12345

# Bulk delete by name from a CSV
python linearb_ops.py teams delete --csv samples/remove_teams.csv
python linearb_ops.py teams delete --csv samples/remove_teams.csv --dry-run
```

**CSV format:**
```csv
name
Backend
Frontend
Platform
```

> Teams synced from your source code provider (e.g. GitHub org teams) cannot be deleted via the API and are skipped with a warning.

#### Manage team members

```bash
# List members
python linearb_ops.py teams members --team-id 12345

# Add a member
python linearb_ops.py teams members --team-id 12345 --add-email dev@company.com
python linearb_ops.py teams members --team-id 12345 --add-email dev@company.com --joined-at 2024-01-01

# Remove a member (email or user ID)
python linearb_ops.py teams members --team-id 12345 --remove dev@company.com
python linearb_ops.py teams members --team-id 12345 --remove 67890
```

#### Backdate membership join dates

Moves the `joined_at` date of existing memberships back to an earlier date, in place (no remove and re-add). A date is never moved forward.

```bash
python linearb_ops.py --dry-run teams backdate --joined-at 2025-01-01
python linearb_ops.py teams backdate --joined-at 2025-01-01 --team-id 123 --team-id 456
```

---

### Users

#### Delete users by email

```bash
python linearb_ops.py users delete --csv samples/remove_users.csv
python linearb_ops.py users delete --csv samples/remove_users.csv --dry-run
```

**CSV format:**
```csv
email
alice.jackson@example.com
bob.brown@example.com
```

#### Reconcile users with a CSV (merged identities)

LinearB merges several identities under one user: a LinearB login plus git, Jira and other integration accounts. All CSV-driven commands match an email against the user's primary email **and** every merged identity's email, so a person whose address only lives on a GitHub identity is not created a second time.

`users reconcile` reports how each CSV person maps to LinearB, and can apply fixes:

```bash
python linearb_ops.py --dry-run users reconcile --csv people.csv            # report only
python linearb_ops.py --dry-run users reconcile --csv people.csv \
    --create-missing --create-logins --set-primary --rename --unmerge-invalid
```

| Status | Meaning | Fix |
|---|---|---|
| resolved | exactly one LinearB user has the email | `--set-primary`, `--rename`, `--create-logins` |
| not found | no LinearB user has it | `--create-missing` (role via `--role`, default `viewer`) |
| split | several LinearB users have it — one person, several records | merge them in the LinearB UI |
| invalid | one LinearB user matches several CSV emails — two people merged | `--unmerge-invalid` |

- `--create-logins` creates a LinearB login for people who only exist as git/Jira identities. The new login shows up as **split** on the next run; merge it into the identity in the LinearB UI.
- `--set-primary` makes the identity whose email matches the CSV the user's primary.
- `--unmerge-invalid` splits a wrongly merged user. The person whose email is the user's **primary** keeps it, and the accounts carrying the other CSV people's emails become their own users. If the primary's email isn't in the CSV, the user is skipped because there's no safe way to pick who keeps it. **An unmerge can only be undone in the LinearB UI:** the public API has no merge endpoint. Split-out users keep the original user's team memberships, so review those afterwards.
- Split users must be merged in the LinearB UI.

**CSV format:** `name,email` (any team CSV works — extra columns are ignored).

#### Set primary identities by source

```bash
python linearb_ops.py users primary --list-sources                     # what's in the account
python linearb_ops.py --dry-run users primary --priority linearb git --domain acme.com
python linearb_ops.py users primary --priority linearb git --team "Engineering"
```

For each user the first source in `--priority` that they have wins: `linearb` (a LinearB login), a category (`git`, `pm`, `hr`, `collaboration`, `cicd`, `sso`, `ai`), or an integration name (`github`, `jira`, ...). The new primary must have an email (unless `--allow-no-email`) on a `--domain` (when given). `--team` limits to a team and its sub-teams.

---

### Remove non-company team members

```bash
python linearb_ops.py --dry-run teams prune --domain acme.com
python linearb_ops.py teams prune --domain acme.com --domain acme.io --team "Engineering"
```

Removes team members with no email on an allowed domain: bots, personal accounts and GitHub noreply addresses. A user is kept when **any** merged identity has an allowed email. Users are only removed from teams, not deleted. If no user at all has an email on the given domains (a typo), the command refuses to run.

---

### Combined delete — users and teams from one CSV

Deletes users first, then teams, from a single CSV file. The CSV can contain an `email` column, a `team`/`name` column, or both.

```bash
python linearb_ops.py delete --csv samples/remove_users_and_teams.csv
python linearb_ops.py delete --csv samples/remove_users_and_teams.csv --dry-run
```

**CSV format** — fill in `email` on rows for users to delete and `team` on rows for teams to delete (a row can have both):
```csv
email,team
alice.jackson@example.com,
bob.brown@example.com,
,Backend
,Frontend
```

---

### Git repositories

Bulk-manage which repositories LinearB monitors, and which teams they belong to. The public API works on repos the git integration has **already discovered**, so repos are matched against that list — nothing is added to the integration itself. Every command supports `--dry-run`, and `--report FILE` writes one line per CSV row with what happened.

```bash
python linearb_ops.py repos integrations                            # git integration ids, for --integration-id
python linearb_ops.py repos list [--state monitored] [--output repos.csv]

python linearb_ops.py --dry-run repos monitor --csv repos.csv --report out.csv
python linearb_ops.py --dry-run repos monitor --match "acme/*" --pushed-since 90d   # no CSV needed
python linearb_ops.py --dry-run repos unmonitor --csv old_repos.csv
python linearb_ops.py --dry-run repos apply --csv plan.csv          # per-row action column
python linearb_ops.py --dry-run repos assign --csv repos.csv --team Backend         # team git scope only

python linearb_ops.py repos health [--stale-days 90] --output health.csv           # read-only
```

**CSV format** — one repository per row, in whatever form you have. Headers are case-insensitive and extra columns are ignored; a plain list with one repo per line works too:

```csv
repo,team
https://github.com/acme/api-gateway.git,Backend
git@github.com:acme/payments.git,Backend;Platform
acme/web-app,Frontend
acme/svc-*,
```

| Column | Accepts |
|---|---|
| `repo` / `url` / `full_name` / `name` | https or SSH URL (GitHub, GitLab, Bitbucket, Azure DevOps, Bitbucket Server, browser links), `org/repo`, a pattern (`acme/svc-*`), or a bare name if it's unique |
| `id` / `provider_id` | LinearB repo id or the provider's id. An id this org doesn't know falls back to the URL, so exports from another org work |
| `team` | Team(s) whose git scope gets the repo, `;`-separated. Teams must exist. Scopes are only added to, never replaced |
| `action` (`repos apply`) | `monitor`, `unmonitor` or `skip`. The `state` column of `repos list` / `repos health` output works too |
| `integration` | Integration id or name, when the same repo is seen by more than one integration |

| Option | Effect |
|---|---|
| `--match PATTERN` | Select repos by pattern instead of (or as well as) a CSV. Repeatable |
| `--pushed-since 90d` | Only monitor repos pushed since a date or span (`90d`, `12w`, `6m`) — skip dead repos |
| `--limit N` | Change at most N repos, to stay under the org's repo quota |
| `--integration-id ID` | Only repos of this git integration. Repeatable |
| `--team NAME` | Team for rows without a `team` value |
| `--no-teams` | Ignore team columns — change monitoring only |
| `--skip-failing` | Skip rows whose `state` is `failing` (e.g. from an old org's export) |

- Repos already in the wanted state are skipped, so runs are safe to repeat. `apply` stops monitoring before it starts, so a full quota frees up first.
- A row that matches nothing, or more than one repo, is never guessed: it's listed in the report as `not_visible`, `ambiguous` or `conflict`.
- Credentials in URLs (`https://user:token@…`) are removed before anything is logged or written to the report.
- If a write fails, the run stops and keeps what was already applied; the report shows what changed and what wasn't attempted.
- Exit code 1 when any row was invalid, ambiguous, conflicting, rejected or failed, or named an unknown team. Repos the integration hasn't discovered yet don't count.
- `repos health` lists failing, stale and active-but-unmonitored repos as a CSV with an `action` column — review it, then feed it to `repos apply`.

---

## 3 — Interactive Wizard (`wizard.py`)

A guided menu for the common operations, with no flags to remember. On first run it asks for your API key (input hidden) and org ID and saves them to `.env`, which git ignores.

```bash
python wizard.py           # guided menu
python wizard.py --check   # verify the API connection and exit
```

Every change runs as a dry run first, and nothing is applied until you type `yes`.

**CSV options** show the file's format before asking for it — each column (required or optional), an example, and the rules that matter — then ask:

```
  Do you have your CSV file ready?
    [1] Yes — enter its path
    [2] No  — save a sample CSV I can fill in
    Enter = back to menu
```

`[2]` saves `sample_<kind>.csv` (header plus example rows) in the current folder to open in Excel or Sheets. You can drag the file into the terminal instead of typing its path, and a mistyped path just asks again.

| # | Option | CLI equivalent |
|---|---|---|
| 1 | Health check | `wizard.py --check` |
| 2 | List all teams | `teams list` |
| 3 | Bulk create users via CSV | — |
| 4 | Bulk upload teams via CSV | `teams sync --csv` |
| 5 | Bulk upload teams with hierarchy via CSV | `teams sync-hierarchy` (asks for columns, `--direct`, `--in-place`, `--full-org`, join date) |
| 6 | Bulk delete teams via CSV | `teams delete --csv` |
| 7 | Bulk delete users via CSV | `users delete --csv` |
| 8 | Create a single team | `teams create` |
| 9 | Enable survey for a team | — |
| 10 | Migrate from Flow (Appfire) | `flow_migrate.py` |
| 11 | Backdate team membership join dates | `teams backdate` |
| 12 | Reconcile users with a CSV (merged identities) | `users reconcile` |
| 13 | Set primary identities by source | `users primary` |
| 14 | Remove non-company team members | `teams prune` |
| 15 | Export teams to CSV (migrate to another org) | `teams export` |
| 16 | Bulk monitor / stop monitoring git repos via CSV (monitor, stop, or per-row action) | `repos monitor` / `repos unmonitor` / `repos apply` |
| 17 | Assign git repositories to teams via CSV | `repos assign` |
| 18 | Git repository health report (read-only) | `repos health` |

---

## 4 — Flow (Appfire) Migration (`flow_migrate.py`)

Migrates teams, users, and team memberships from a Flow workspace into LinearB with a single command — no CSV exports or manual mapping required.

**What gets migrated:**

| Flow entity | LinearB entity | Notes |
|---|---|---|
| Teams | Teams | Full hierarchy preserved (parent → child) |
| Users | Users | Email-addressable accounts only, role = viewer |
| Team memberships | Team members | `joined_at` defaults to 1 year ago |

**What is not migrated:** hidden teams (skipped by default), SSO-only users with no email, membership roles (contributor/manager — no LinearB equivalent).

### CLI

```bash
# Dry run — connects to Flow, prints what would be created, makes zero LinearB calls
python flow_migrate.py \
  --workspace mycompany \
  --flow-key  <FLOW_API_KEY> \
  --linearb-key <LINEARB_API_KEY> \
  --dry-run

# Apply (creates teams, users, memberships in LinearB)
python flow_migrate.py \
  --workspace mycompany \
  --flow-key  <FLOW_API_KEY> \
  --linearb-key <LINEARB_API_KEY>
```

Environment variables `FLOW_WORKSPACE`, `FLOW_API_KEY`, and `LINEARB_API_KEY` are used automatically when set.

### Wizard

```bash
python wizard.py   # → select [10] Migrate from Flow (Appfire)
```

The wizard prompts for credentials interactively (API key input is hidden), runs a dry-run preview, and requires `yes` to apply.

### Test without credentials

```bash
python test_flow_mock.py            # normal dry-run with dummy data
python test_flow_mock.py --all      # all scenarios: normal, hidden teams, cycle, deep hierarchy
```

### Getting a Flow API key

Flow → Settings → API Keys → Create key. The workspace ID is the subdomain of your Flow URL (e.g. `mycompany` from `mycompany.appfireflow.com`).

---

## Sample files

Ready-to-use CSV templates are in the `samples/` directory. In the wizard, every CSV option can also save a sample for you (`[2]` at the file prompt).

| File | Used with |
|---|---|
| `samples/teams.csv` | `teams sync --csv` |
| `samples/demo_team.csv` | `teams sync --csv` (with `joined_at`) |
| `samples/demo_hierarchy.csv` | `teams sync-hierarchy --csv` |
| `samples/demo_hierarchy_reorg.csv` | `teams sync-hierarchy --csv` (re-run to move teams) |
| `samples/remove_teams.csv` | `teams delete --csv` |
| `samples/remove_users.csv` | `users delete --csv` |
| `samples/remove_users_and_teams.csv` | `delete --csv` |

---

## Architecture

```
linearb-api-toolkit/
│
├── run.py                  # Metric ingestion CLI
├── linearb_ops.py          # LinearB API operations CLI
├── wizard.py               # Interactive guided menu (calls linearb_ops functions)
├── flow_migrate.py         # Flow → LinearB migration CLI
├── toolkit_config.py       # Shared config loading + secret resolution (--config, --mode)
├── toolkit_logging.py      # Shared logging with secret masking
├── toolkit_repos.py        # Repo CSV reading, URL matching, planning, reports (no API calls)
├── csv_formats.py          # Wizard CSV format screens + sample files (one spec per CSV)
├── test_flow_mock.py       # Flow migration smoke test (no credentials needed)
│
├── connectors/             # External tool → LinearB metric connectors
│   ├── sonar.py            # SonarCloud / SonarQube (fully implemented)
│   ├── snyk.py             # Snyk (fully implemented)
│   ├── jenkins.py          # Jenkins (fully implemented)
│   └── flow.py             # Flow (Appfire) API client
│
├── base/
│   └── connector.py        # BaseConnector — shared fetch → transform → push logic
│
├── linearb/                # LinearB API client package
│   ├── client.py           # Shared auth, pagination, async job polling
│   ├── teams.py            # Teams V2 API — full CRUD + member management
│   ├── users.py            # Users API — CRUD, email lookup, set primary, unmerge
│   ├── identities.py       # Merged-identity matching and planning (no API calls)
│   ├── repositories.py     # Git repositories — list + bulk monitor / unmonitor
│   ├── git_scope.py        # Team git scope — read + additive repo assignment
│   ├── integrations.py     # Integrations — git integration ids
│   ├── services.py         # Services API — CRUD
│   ├── deployments.py      # Deployments API — create + list
│   └── measurements.py     # Measurements V2 API — query + export
│
├── samples/                # Example CSV files for all bulk operations
├── config.yaml             # Non-sensitive config — secrets come from env vars
└── .env.example            # Full list of supported environment variables
```

### Extending the toolkit

**Add a new external tool connector:**
1. Create `connectors/<name>.py` — subclass `BaseConnector`, implement `fetch_metrics()` and `transform()`
2. Register it in `CONNECTOR_REGISTRY` in `run.py`
3. Add a config block under `connectors:` in `config.yaml`
4. Add any secrets to `SECRET_ENV_MAP` in `toolkit_config.py`, `.env.example`, and the GitHub Actions workflow

**Add a new LinearB API resource:**
1. Create `linearb/<resource>.py` — use `LinearBClient` for all HTTP calls (`get`, `post`, `patch`, `delete`, `paginate`, `wait_for_job`)
2. Add a subparser in `linearb_ops.py`'s `build_parser()`
3. Add handler functions and wire them into `main()`

---

## Security

All secrets (API keys, tokens) are loaded from environment variables — never hardcoded in config files. `config.yaml` only contains non-sensitive values (repo mappings, org names, enabled flags). `.env` is git-ignored.

**Customer data never goes in the repository.** Every file the toolkit reads or writes for a customer — user and team CSVs, team exports, repo lists, `--report` files, health checks, wizard samples, logs, per-customer `--config` files — is git-ignored wherever it's saved. Only the made-up examples in `samples/` and the test fixtures are tracked, and a test (`tests/test_repo_hygiene.py`) fails if a data file is ever committed with `git add -f` or a sample uses a real-looking email domain.

---

## License

[Apache License 2.0](LICENSE)
