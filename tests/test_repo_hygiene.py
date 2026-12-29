"""
tests/test_repo_hygiene.py
━━━━━━━━━━━━━━━━━━━━━━━━━━
Pillar: Security
No customer data in the repository.

Key invariants:
  - No data file (CSV, spreadsheet, log, per-customer config) is tracked outside
    samples/ and tests/fixtures/ — .gitignore keeps them out, this catches `git add -f`.
  - Shipped samples and fixtures only use made-up email domains.
  - The scheduled GitHub Action is opt-in (repository variable), never on by default.
"""

import csv
import os
import re
import subprocess

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

DATA_EXT = (".csv", ".tsv", ".xlsx", ".xls", ".log")
ALLOWED_DATA_DIRS = ("samples/", "tests/fixtures/")
ALLOWED_ROOT_CONFIG = {"config.yaml"}
# Domains reserved for examples or plainly made up
EXAMPLE_DOMAINS = {"example.com", "example.org", "acmedemo.com", "acme.com", "company.com"}


def _tracked() -> list[str]:
    try:
        out = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True, text=True, check=True)
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("not a git checkout")
    return [line for line in out.stdout.splitlines() if line]


def test_no_data_files_outside_samples_and_fixtures():
    bad = [f for f in _tracked()
           if f.lower().endswith(DATA_EXT) and not f.startswith(ALLOWED_DATA_DIRS)]
    assert not bad, f"customer data files must not be committed: {bad}"


def test_no_per_customer_config_at_root():
    bad = [f for f in _tracked()
           if "/" not in f and f.endswith((".yaml", ".yml")) and f not in ALLOWED_ROOT_CONFIG]
    assert not bad, f"per-customer config files must not be committed: {bad}"


def test_samples_use_example_domains_only():
    emails = re.compile(r"[A-Za-z0-9._%+-]+@([A-Za-z0-9.-]+\.[A-Za-z]{2,})")
    bad = {}
    for f in _tracked():
        if f.startswith(ALLOWED_DATA_DIRS) and f.endswith((".csv", ".json")):
            with open(os.path.join(ROOT, f), encoding="utf-8-sig") as fh:
                domains = {d.lower() for d in emails.findall(fh.read())}
            if domains - EXAMPLE_DOMAINS:
                bad[f] = sorted(domains - EXAMPLE_DOMAINS)
    assert not bad, f"samples/fixtures must use made-up domains ({sorted(EXAMPLE_DOMAINS)}): {bad}"


def test_samples_are_valid_csv_with_header():
    for f in _tracked():
        if f.startswith("samples/") and f.endswith(".csv"):
            with open(os.path.join(ROOT, f), newline="", encoding="utf-8-sig") as fh:
                rows = list(csv.reader(fh))
            assert rows and all(h.strip() for h in rows[0]), f"{f}: missing header"


def test_customer_files_are_gitignored():
    for path in ("customer_list.csv", "reports/out.csv", "nested/teams_export.csv", "run.log",
                 "acme.yaml", "sample_teams.csv", "repo_health_2026-01-01.csv"):
        r = subprocess.run(["git", "check-ignore", "-q", "--no-index", path], cwd=ROOT)
        if r.returncode == 128:
            pytest.skip("not a git checkout")
        assert r.returncode == 0, f"{path} is not ignored"
    for path in ("samples/teams.csv", "config.yaml"):
        r = subprocess.run(["git", "check-ignore", "-q", "--no-index", path], cwd=ROOT)
        assert r.returncode == 1, f"{path} should stay trackable"


def test_scheduled_workflow_is_opt_in():
    wf = os.path.join(ROOT, ".github", "workflows", "metrics-sync.yml")
    if not os.path.exists(wf):
        return
    text = open(wf, encoding="utf-8").read()
    if "schedule:" in text:
        assert "vars.METRICS_SYNC_ENABLED == 'true'" in text, \
            "scheduled runs must be gated on the METRICS_SYNC_ENABLED repository variable"
