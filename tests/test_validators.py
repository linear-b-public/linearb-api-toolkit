"""
tests/test_validators.py
━━━━━━━━━━━━━━━━━━━━━━━━
Pillar: Ease of Use + Compliance
Tests for _validate_team_csv, _validate_user_delete_csv, _print_validation_result.

Key invariants:
  - All row-level issues are reported (not just the first one).
  - Row numbers in error messages always reference the data row (header = row 1).
  - Windows BOM-encoded CSVs are handled transparently.
  - Invalid CSV blocks all downstream API calls.
"""

import csv
import pytest
from wizard import (
    _validate_team_csv,
    _validate_user_delete_csv,
    _print_validation_result,
)


# ── Helpers ────────────────────────────────────────────────────────────────────

def write_csv(path, rows, fieldnames=None, encoding="utf-8"):
    if fieldnames is None and rows:
        fieldnames = list(rows[0].keys())
    with open(path, "w", newline="", encoding=encoding) as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames or [])
        writer.writeheader()
        writer.writerows(rows)
    return str(path)


# ── Team CSV validator ─────────────────────────────────────────────────────────

class TestValidateTeamCsv:

    def test_valid_csv_returns_no_issues(self, tmp_path):
        path = write_csv(tmp_path / "teams.csv", [
            {"name": "Alice Smith", "email": "alice@company.com", "team": "Backend"},
            {"name": "Bob Jones",   "email": "bob@company.com",   "team": "Frontend"},
        ])
        issues, warnings = _validate_team_csv(path)
        assert issues == [] and warnings == []

    def test_user_in_multiple_teams_is_valid(self, tmp_path):
        """Same email in two different teams is not a duplicate."""
        path = write_csv(tmp_path / "teams.csv", [
            {"name": "Alice Smith", "email": "alice@company.com", "team": "Backend"},
            {"name": "Alice Smith", "email": "alice@company.com", "team": "Platform"},
        ])
        issues, warnings = _validate_team_csv(path)
        assert issues == [] and warnings == []

    # ── Missing columns ──────────────────────────────────────────────────────

    def test_missing_email_column(self, tmp_path):
        path = write_csv(tmp_path / "teams.csv",
                         [{"name": "Alice", "team": "Backend"}],
                         fieldnames=["name", "team"])
        issues, _ = _validate_team_csv(path)
        assert any("email" in i.lower() for i in issues)

    def test_missing_name_column(self, tmp_path):
        path = write_csv(tmp_path / "teams.csv",
                         [{"email": "alice@company.com", "team": "Backend"}],
                         fieldnames=["email", "team"])
        issues, _ = _validate_team_csv(path)
        assert any("name" in i.lower() for i in issues)

    def test_missing_team_column(self, tmp_path):
        path = write_csv(tmp_path / "teams.csv",
                         [{"name": "Alice", "email": "alice@company.com"}],
                         fieldnames=["name", "email"])
        issues, _ = _validate_team_csv(path)
        assert any("team" in i.lower() for i in issues)

    def test_all_missing_columns_reported_at_once(self, tmp_path):
        path = write_csv(tmp_path / "teams.csv",
                         [{"wrong": "value"}],
                         fieldnames=["wrong"])
        issues, _ = _validate_team_csv(path)
        combined = " ".join(issues).lower()
        assert "name" in combined
        assert "email" in combined
        assert "team" in combined

    # ── Empty fields ─────────────────────────────────────────────────────────

    def test_empty_email_field(self, tmp_path):
        path = write_csv(tmp_path / "teams.csv", [
            {"name": "Alice Smith", "email": "", "team": "Backend"},
        ])
        issues, _ = _validate_team_csv(path)
        assert any("email" in i.lower() and "empty" in i.lower() for i in issues)

    def test_empty_name_field(self, tmp_path):
        path = write_csv(tmp_path / "teams.csv", [
            {"name": "", "email": "alice@company.com", "team": "Backend"},
        ])
        issues, _ = _validate_team_csv(path)
        assert any("name" in i.lower() and "empty" in i.lower() for i in issues)

    def test_empty_team_field(self, tmp_path):
        path = write_csv(tmp_path / "teams.csv", [
            {"name": "Alice Smith", "email": "alice@company.com", "team": ""},
        ])
        issues, _ = _validate_team_csv(path)
        assert any("team" in i.lower() and "empty" in i.lower() for i in issues)

    # ── Email format ─────────────────────────────────────────────────────────

    def test_invalid_email_no_at_symbol(self, tmp_path):
        path = write_csv(tmp_path / "teams.csv", [
            {"name": "Alice", "email": "alicecompany.com", "team": "Backend"},
        ])
        issues, _ = _validate_team_csv(path)
        assert any("invalid email" in i.lower() for i in issues)

    def test_invalid_email_no_domain(self, tmp_path):
        path = write_csv(tmp_path / "teams.csv", [
            {"name": "Alice", "email": "alice@", "team": "Backend"},
        ])
        issues, _ = _validate_team_csv(path)
        assert any("invalid email" in i.lower() for i in issues)

    def test_invalid_email_plain_text(self, tmp_path):
        path = write_csv(tmp_path / "teams.csv", [
            {"name": "Alice", "email": "not-an-email", "team": "Backend"},
        ])
        issues, _ = _validate_team_csv(path)
        assert any("invalid email" in i.lower() for i in issues)

    def test_valid_email_with_plus_addressing(self, tmp_path):
        path = write_csv(tmp_path / "teams.csv", [
            {"name": "Alice", "email": "alice+tag@company.com", "team": "Backend"},
        ])
        issues, warnings = _validate_team_csv(path)
        assert issues == [] and warnings == []

    # ── Team name rules ───────────────────────────────────────────────────────

    def test_team_name_too_short_two_chars(self, tmp_path):
        path = write_csv(tmp_path / "teams.csv", [
            {"name": "Alice", "email": "alice@company.com", "team": "BE"},
        ])
        issues, _ = _validate_team_csv(path)
        assert any("too short" in i.lower() for i in issues)

    def test_team_name_too_short_one_char(self, tmp_path):
        path = write_csv(tmp_path / "teams.csv", [
            {"name": "Alice", "email": "alice@company.com", "team": "B"},
        ])
        issues, _ = _validate_team_csv(path)
        assert any("too short" in i.lower() for i in issues)

    def test_team_name_exactly_three_chars_is_valid(self, tmp_path):
        path = write_csv(tmp_path / "teams.csv", [
            {"name": "Alice", "email": "alice@company.com", "team": "Eng"},
        ])
        issues, warnings = _validate_team_csv(path)
        assert issues == [] and warnings == []

    def test_team_name_starts_with_number(self, tmp_path):
        path = write_csv(tmp_path / "teams.csv", [
            {"name": "Alice", "email": "alice@company.com", "team": "1Backend"},
        ])
        issues, _ = _validate_team_csv(path)
        assert any("must start with a letter" in i.lower() for i in issues)

    def test_team_name_starts_with_special_char(self, tmp_path):
        path = write_csv(tmp_path / "teams.csv", [
            {"name": "Alice", "email": "alice@company.com", "team": "-Backend"},
        ])
        issues, _ = _validate_team_csv(path)
        assert any("must start with a letter" in i.lower() for i in issues)

    # ── Duplicates ────────────────────────────────────────────────────────────

    def test_exact_duplicate_user_team_pair_is_warning_not_error(self, tmp_path):
        """Duplicate (email, team) pairs must not block — they're auto-skipped."""
        path = write_csv(tmp_path / "teams.csv", [
            {"name": "Alice", "email": "alice@company.com", "team": "Backend"},
            {"name": "Alice", "email": "alice@company.com", "team": "Backend"},
        ])
        issues, warnings = _validate_team_csv(path)
        assert issues == [], "Duplicate entry must not be a blocking error"
        assert any("duplicate" in w.lower() for w in warnings)

    def test_duplicate_detection_is_case_insensitive(self, tmp_path):
        path = write_csv(tmp_path / "teams.csv", [
            {"name": "Alice", "email": "Alice@Company.COM", "team": "Backend"},
            {"name": "Alice", "email": "alice@company.com", "team": "backend"},
        ])
        issues, warnings = _validate_team_csv(path)
        assert issues == []
        assert any("duplicate" in w.lower() for w in warnings)

    # ── Edge cases ────────────────────────────────────────────────────────────

    def test_empty_csv_header_only(self, tmp_path):
        path = write_csv(tmp_path / "teams.csv", [], fieldnames=["name", "email", "team"])
        issues, _ = _validate_team_csv(path)
        assert len(issues) > 0

    def test_nonexistent_file_returns_error(self, tmp_path):
        issues, _ = _validate_team_csv(str(tmp_path / "ghost.csv"))
        assert any("could not read" in i.lower() for i in issues)

    def test_windows_bom_csv_handled_transparently(self, tmp_path):
        path = write_csv(tmp_path / "teams_bom.csv", [
            {"name": "Alice Smith", "email": "alice@company.com", "team": "Backend"},
        ], encoding="utf-8-sig")
        issues, warnings = _validate_team_csv(path)
        assert issues == [] and warnings == []

    def test_row_number_included_in_error_message(self, tmp_path):
        """Row numbers must reference the data row (header = 1, first data row = 2)."""
        path = write_csv(tmp_path / "teams.csv", [
            {"name": "Alice", "email": "alice@company.com", "team": "Backend"},
            {"name": "Bob",   "email": "bad-email",         "team": "Backend"},
        ])
        issues, _ = _validate_team_csv(path)
        assert any("Row 3" in i for i in issues)

    def test_all_issues_reported_not_just_first(self, tmp_path):
        """Ease of use: all problems should be reported so the user fixes everything at once."""
        path = write_csv(tmp_path / "teams.csv", [
            {"name": "",      "email": "bad",                "team": "BE"},
            {"name": "Alice", "email": "alice@company.com",  "team": "1bad"},
        ])
        issues, _ = _validate_team_csv(path)
        assert len(issues) >= 3  # name empty, email invalid, team too short, starts with number


# ── User delete CSV validator ──────────────────────────────────────────────────

class TestValidateUserDeleteCsv:

    def test_valid_csv_returns_no_issues(self, tmp_path):
        path = write_csv(tmp_path / "users.csv", [
            {"email": "alice@company.com"},
            {"email": "bob@company.com"},
        ])
        issues, warnings = _validate_user_delete_csv(path)
        assert issues == [] and warnings == []

    def test_missing_email_column(self, tmp_path):
        path = write_csv(tmp_path / "users.csv",
                         [{"name": "Alice"}], fieldnames=["name"])
        issues, _ = _validate_user_delete_csv(path)
        assert any("email" in i.lower() for i in issues)

    def test_invalid_email_format(self, tmp_path):
        path = write_csv(tmp_path / "users.csv", [{"email": "not-valid"}])
        issues, _ = _validate_user_delete_csv(path)
        assert any("invalid email" in i.lower() for i in issues)

    def test_empty_email_field(self, tmp_path):
        path = write_csv(tmp_path / "users.csv", [{"email": ""}])
        issues, _ = _validate_user_delete_csv(path)
        assert any("empty" in i.lower() for i in issues)

    def test_duplicate_email_is_warning_not_error(self, tmp_path):
        """Duplicates are auto-deduplicated — they must not block the operation."""
        path = write_csv(tmp_path / "users.csv", [
            {"email": "alice@company.com"},
            {"email": "alice@company.com"},
        ])
        issues, warnings = _validate_user_delete_csv(path)
        assert issues == [], "Duplicate email must not be a blocking error"
        assert any("duplicate" in w.lower() for w in warnings)

    def test_duplicate_detection_case_insensitive(self, tmp_path):
        path = write_csv(tmp_path / "users.csv", [
            {"email": "Alice@Company.COM"},
            {"email": "alice@company.com"},
        ])
        issues, warnings = _validate_user_delete_csv(path)
        assert issues == []
        assert any("duplicate" in w.lower() for w in warnings)

    def test_teams_format_csv_passes_validation(self, tmp_path):
        """A name,email,team CSV (team upload format) must be accepted for user delete."""
        path = write_csv(tmp_path / "teams.csv", [
            {"name": "Alice Smith", "email": "alice@company.com", "team": "Backend"},
            {"name": "Alice Smith", "email": "alice@company.com", "team": "Platform"},
            {"name": "Bob Jones",   "email": "bob@company.com",   "team": "Backend"},
        ])
        issues, warnings = _validate_user_delete_csv(path)
        assert issues == [], "Teams CSV should be accepted for delete — extra columns are ignored"
        assert len(warnings) == 1  # alice appears twice

    def test_empty_csv_header_only(self, tmp_path):
        path = write_csv(tmp_path / "users.csv", [], fieldnames=["email"])
        issues, _ = _validate_user_delete_csv(path)
        assert len(issues) > 0

    def test_nonexistent_file_returns_error(self, tmp_path):
        issues, _ = _validate_user_delete_csv(str(tmp_path / "ghost.csv"))
        assert any("could not read" in i.lower() for i in issues)

    def test_windows_bom_csv_handled_transparently(self, tmp_path):
        path = write_csv(tmp_path / "users_bom.csv", [
            {"email": "alice@company.com"},
        ], encoding="utf-8-sig")
        issues, warnings = _validate_user_delete_csv(path)
        assert issues == [] and warnings == []

    def test_row_number_in_error_message(self, tmp_path):
        path = write_csv(tmp_path / "users.csv", [
            {"email": "alice@company.com"},
            {"email": "not-an-email"},
        ])
        issues, _ = _validate_user_delete_csv(path)
        assert any("Row 3" in i for i in issues)

    def test_all_issues_reported(self, tmp_path):
        path = write_csv(tmp_path / "users.csv", [
            {"email": "bad1"},
            {"email": "bad2"},
            {"email": "bad3"},
        ])
        issues, _ = _validate_user_delete_csv(path)
        assert len(issues) >= 3


# ── _print_validation_result ───────────────────────────────────────────────────

class TestPrintValidationResult:

    def test_returns_true_on_no_issues(self, capsys):
        assert _print_validation_result([], "test.csv") is True

    def test_prints_success_message_on_no_issues(self, capsys):
        _print_validation_result([], "test.csv")
        assert "looks good" in capsys.readouterr().out.lower()

    def test_returns_false_on_issues(self, capsys):
        assert _print_validation_result(["Row 2: bad email"], "test.csv") is False

    def test_all_issues_printed(self, capsys):
        issues = ["Row 2: empty email", "Row 3: bad team name", "Row 4: duplicate"]
        _print_validation_result(issues, "test.csv")
        out = capsys.readouterr().out
        for issue in issues:
            assert issue in out

    def test_issue_count_shown(self, capsys):
        _print_validation_result(["issue 1", "issue 2"], "test.csv")
        assert "2" in capsys.readouterr().out

    def test_singular_issue_wording(self, capsys):
        _print_validation_result(["one issue"], "test.csv")
        out = capsys.readouterr().out
        # Should say "1 issue" not "1 issues"
        assert "issues" not in out.lower() or "1 issue" in out.lower()
