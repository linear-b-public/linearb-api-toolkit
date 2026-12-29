"""
tests/test_csv_formats.py
━━━━━━━━━━━━━━━━━━━━━━━━━
Pillar: Ease of Use
The wizard's CSV format screens and the sample CSVs it saves (csv_formats.py).

Key invariants:
  - Every sample, read back through its option's real reader/validator, has no issues —
    the screen can't promise a format the code doesn't accept.
  - The screen shows every column and every example value, within the terminal width.
  - The path prompt asks first ([1] path / [2] save a sample / Enter = back), re-asks on a
    bad path, accepts drag-and-drop paths, and refuses the untouched sample.
"""

import csv

import pytest

import csv_formats as cf
import toolkit_repos as tr
import wizard
from linearb_ops import VALID_ROLES, _parse_hierarchical_csv, read_csv


def _sample(tmp_path, fmt):
    path = str(tmp_path / fmt.sample_name)
    cf.write_sample(fmt, path)
    return path


# ── Rendering ─────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("fmt", cf.ALL, ids=lambda f: f.slug)
def test_screen_shows_every_column_and_example_value(fmt):
    text = cf.render(fmt, w=80)
    for section in ("CSV format:", "Columns", "Example"):
        assert section in text
    for c in fmt.columns:
        assert c.name in text
    for row in fmt.rows:
        for v in row:
            assert v in text


@pytest.mark.parametrize("w", [64, 80, 100])
@pytest.mark.parametrize("fmt", cf.ALL, ids=lambda f: f.slug)
def test_prose_lines_fit_the_width(fmt, w):
    """Wrapped text stays inside the width; only the example table may be wider."""
    lines = cf.render(fmt, w=w).split("\n")
    start, end = lines.index("  Example"), next(
        i for i, l in enumerate(lines) if l.startswith("  ") and l.strip() in ("Good to know", "Result")
    ) if fmt.notes or fmt.extra else len(lines)
    for i, line in enumerate(lines):
        if not start <= i < end:
            assert len(line) <= w, line


def test_required_and_optional_are_labelled():
    text = cf.render(cf.REPOS_MONITOR, w=80)
    assert "repo   required" in text and "team   optional" in text


def test_style_codes_are_applied_and_plain_has_none():
    styled = cf.render(cf.USERS_DELETE, cf.Style(bold="<b>", dim="<d>", cyan="<c>", yellow="<y>", reset="</>"))
    assert "<b>Columns</>" in styled and "<y>required</>" in styled
    assert "\033" not in cf.render(cf.USERS_DELETE)


# ── Samples parse through each option's real reader ──────────────────────────

def test_sample_is_header_plus_example_rows(tmp_path):
    rows = list(csv.reader(open(_sample(tmp_path, cf.REPOS_APPLY))))
    assert rows[0] == ["repo", "action", "team"] and len(rows) == 1 + len(cf.REPOS_APPLY.rows)


def test_users_create_sample(tmp_path):
    rows = read_csv(_sample(tmp_path, cf.USERS_CREATE))
    assert all(r["name"] and r["email"] for r in rows)
    assert all((r["role"] or "viewer") in VALID_ROLES for r in rows)


@pytest.mark.parametrize("fmt", [cf.USERS_RECONCILE])
def test_email_samples(tmp_path, fmt):
    rows = read_csv(_sample(tmp_path, fmt))
    assert rows and all("@" in r["email"] for r in rows)


def test_teams_flat_sample_validates(tmp_path):
    issues, _ = wizard._validate_team_csv(_sample(tmp_path, cf.TEAMS_FLAT))
    assert issues == []


def test_users_delete_sample_validates(tmp_path):
    issues, _ = wizard._validate_user_delete_csv(_sample(tmp_path, cf.USERS_DELETE))
    assert issues == []


def test_teams_delete_sample(tmp_path):
    names, mode = wizard._extract_team_names_from_csv(_sample(tmp_path, cf.TEAMS_DELETE))
    assert names == ["Backend", "Frontend"] and mode == "simple"


def test_hierarchy_sample_builds_the_tree_the_screen_shows(tmp_path):
    levels, users = _parse_hierarchical_csv(_sample(tmp_path, cf.TEAMS_HIERARCHY))
    parents = {k: v for level in levels for k, v in level.items()}
    assert parents == {"Company": None, "Engineering": "Company", "Revenue": "Company",
                       "Backend": "Engineering", "Platform": "Engineering", "Sales": "Revenue"}
    teams = {u["email"]: u["teams"] for u in users}
    assert teams == {"alice@company.com": ["Backend"], "bob@company.com": ["Engineering"],
                     "carol@company.com": ["Sales"]}


_REPOS = [{"id": i, "name": n, "http_url": f"https://github.com/acme/{n}.git", "state": s,
           "integration_id": 1}
          for i, (n, s) in enumerate([("api-gateway", "discovered"), ("web-app", "discovered"),
                                      ("svc-auth", "discovered"), ("old-service", "monitored"),
                                      ("legacy-billing", "monitored")], 1)]


@pytest.mark.parametrize("fmt, target", [(cf.REPOS_MONITOR, "monitored"),
                                         (cf.REPOS_UNMONITOR, "not_monitored"),
                                         (cf.REPOS_APPLY, None), (cf.REPOS_ASSIGN, None)],
                         ids=lambda x: getattr(x, "slug", str(x)))
def test_repo_samples_match_with_no_problems(tmp_path, fmt, target):
    rows = tr.read_repo_csv(_sample(tmp_path, fmt))
    plan = tr.plan_repos(rows, _REPOS, target, use_action_column=(fmt is cf.REPOS_APPLY))
    assert len(rows) == len(fmt.rows)
    assert not (plan["invalid"] or plan["ambiguous"] or plan["conflicts"] or plan["missing"])


# ── Path prompt ───────────────────────────────────────────────────────────────

def _answers(monkeypatch, *values):
    it = iter(values)
    monkeypatch.setattr("builtins.input", lambda *_: next(it))


def test_enter_goes_back_to_menu(monkeypatch):
    _answers(monkeypatch, "1", "")
    assert wizard._ask_csv_path(cf.USERS_DELETE) is None


def test_choice_2_saves_sample_then_refuses_it_untouched(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    sample = tmp_path / cf.USERS_DELETE.sample_name
    _answers(monkeypatch, "2", str(sample), "")
    assert wizard._ask_csv_path(cf.USERS_DELETE) is None
    out = capsys.readouterr().out
    assert sample.exists() and "Saved" in out and "example rows still in it" in out


def test_choice_1_asks_for_path(tmp_path, monkeypatch, capsys):
    good = tmp_path / "people.csv"
    good.write_text("email\na@b.co\n")
    _answers(monkeypatch, "1", str(good))
    assert wizard._ask_csv_path(cf.USERS_DELETE) == str(good)
    out = capsys.readouterr().out
    assert "Do you have your CSV file ready?" in out and "[2] No  — save a sample" in out


def test_enter_at_choice_goes_back(monkeypatch):
    _answers(monkeypatch, "")
    assert wizard._ask_csv_path(cf.USERS_DELETE) is None


def test_bad_choice_reasks(tmp_path, monkeypatch, capsys):
    good = tmp_path / "people.csv"
    good.write_text("email\na@b.co\n")
    _answers(monkeypatch, "3", "1", str(good))
    assert wizard._ask_csv_path(cf.USERS_DELETE) == str(good)
    assert "Type 1 or 2" in capsys.readouterr().out


def test_path_pasted_at_choice_is_accepted(tmp_path, monkeypatch):
    good = tmp_path / "people.csv"
    good.write_text("email\na@b.co\n")
    _answers(monkeypatch, str(good))
    assert wizard._ask_csv_path(cf.USERS_DELETE) == str(good)


def test_bad_path_at_choice_moves_to_path_prompt(tmp_path, monkeypatch, capsys):
    good = tmp_path / "people.csv"
    good.write_text("email\na@b.co\n")
    _answers(monkeypatch, str(tmp_path / "nope.csv"), str(good))
    assert wizard._ask_csv_path(cf.USERS_DELETE) == str(good)
    assert "File not found" in capsys.readouterr().out


def test_filled_in_sample_is_accepted(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    sample = tmp_path / cf.USERS_DELETE.sample_name
    cf.write_sample(cf.USERS_DELETE, str(sample))
    sample.write_text("email\ndana@corp.com\n")
    _answers(monkeypatch, str(sample))
    assert wizard._ask_csv_path(cf.USERS_DELETE) == str(sample)


def test_existing_sample_not_overwritten_without_yes(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    sample = tmp_path / cf.USERS_DELETE.sample_name
    sample.write_text("email\nmine@corp.com\n")
    _answers(monkeypatch, "2", "n", "")
    wizard._ask_csv_path(cf.USERS_DELETE)
    assert sample.read_text() == "email\nmine@corp.com\n"


def test_bad_path_and_folder_reprompt(tmp_path, monkeypatch, capsys):
    good = tmp_path / "my file.csv"
    good.write_text("email\na@b.co\n")
    _answers(monkeypatch, "1", str(tmp_path / "nope.csv"), str(tmp_path), str(good))
    assert wizard._ask_csv_path(cf.USERS_DELETE) == str(good)
    out = capsys.readouterr().out
    assert "File not found" in out and "That's a folder" in out


@pytest.mark.parametrize("typed", ["'{p}'", '"{p}"', "{e}", "  {p}  "])
def test_drag_and_drop_forms_accepted(tmp_path, monkeypatch, typed):
    good = tmp_path / "my file.csv"
    good.write_text("email\na@b.co\n")
    _answers(monkeypatch, typed.format(p=str(good), e=str(good).replace(" ", "\\ ")))
    assert wizard._ask_csv_path(cf.USERS_DELETE) == str(good)


def test_home_dir_expanded(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "x.csv").write_text("email\na@b.co\n")
    _answers(monkeypatch, "~/x.csv")
    assert wizard._ask_csv_path(cf.USERS_DELETE) == str(tmp_path / "x.csv")
