# Flow API Fixtures

Realistic dummy responses that mirror the actual Flow customer API envelope:

```json
{ "count": N, "next": "<url|null>", "previous": "<url|null>", "results": [...] }
```

## Files

| File | Purpose |
|---|---|
| `teams.json` | All 7 teams in one page — normal happy path |
| `users.json` | All 6 users in one page — includes one `null`-email SSO-only user |
| `memberships.json` | All 6 membership records — contributor and manager roles |
| `teams_page1.json` | First 4 teams with a `next` cursor URL — pagination regression |
| `teams_page2.json` | Remaining 3 teams with `next: null` — pagination regression |
| `counts.json` | `limit=1` responses for both `/teams/` and `/users/` — used by `get_counts()` tests |

## Org structure (Acme)

```
Acme  (root, SHOW)
├── Engineering  (SHOW)
│   ├── Backend   (SHOW)
│   └── Frontend  (SHOW)
├── Revenue  (SHOW)
│   └── Sales  (SHOW)
└── Secret Ops  (HIDE — filtered when skip_hidden=True)
```

Users: Alice Smith, Bob Jones, Carol White, Dave Brown, Frank Green (all with email) + Eve SSO-Only (null email — always dropped during migration).

## Usage in tests

```python
import json
from pathlib import Path

FIXTURE_DIR = Path(__file__).parent / "fixtures" / "flow"

def load_fixture(name):
    return json.loads((FIXTURE_DIR / name).read_text())

# Full envelope (count, next, previous, results):
teams_response = load_fixture("teams.json")
assert teams_response["count"] == 7

# Just the results list (what FlowClient methods return after parsing):
teams = teams_response["results"]
```

`test_flow_mock.py` loads `MOCK_TEAMS`, `MOCK_USERS`, and `MOCK_MEMBERSHIPS` from these files automatically.

## Adding scenarios

To test a new edge case, add a new fixture file and reference it in your test. No need to touch `test_flow_mock.py` or `tests/test_flow_migrate.py` for data-only changes.
