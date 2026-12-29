#!/usr/bin/env python3
"""
LinearB Connector — Mapping Preview
------------------------------------
Shows exactly what SonarCloud metrics map to in LinearB
before anything gets pushed.

Usage:
  python preview_mapping.py
  python preview_mapping.py --token YOUR_TOKEN --org your-org --project your-org_your-repo
"""

import argparse
import json
import sys
from datetime import datetime, timezone

try:
    import requests
    import yaml
except ImportError:
    print("Run:  pip install requests pyyaml")
    sys.exit(1)

# Single source of truth: the connector itself
from connectors.sonar import SONAR_METRICS, METRIC_UNIT_PREFIX, RATING_LABELS  # noqa: E402
from toolkit_config import DEFAULT_CONFIG_PATH, add_config_argument  # noqa: E402
from toolkit_config import load_config as _load_config  # noqa: E402

DESCRIPTIONS = {
    "bugs":                     "Reliability issues",
    "vulnerabilities":          "Security vulnerabilities",
    "security_hotspots":        "Hotspots to review",
    "code_smells":              "Maintainability issues",
    "duplicated_lines_density": "% duplicated lines",
    "coverage":                 "% code covered by tests",
    "reliability_rating":       "Reliability grade (1=A … 5=E)",
    "security_rating":          "Security grade (1=A … 5=E)",
    "sqale_rating":             "Maintainability grade",
    "sqale_debt_ratio":         "Tech debt ratio (%)",
    "ncloc":                    "Lines of code",
}

GREEN  = "\033[92m"
YELLOW = "\033[93m"
RED    = "\033[91m"
CYAN   = "\033[96m"
BOLD   = "\033[1m"
DIM    = "\033[2m"
RESET  = "\033[0m"


# The placeholder values shipped in config.yaml — a real org or project may still start with "your-"
PLACEHOLDER_ORG = "your-sonarcloud-org"
PLACEHOLDER_PROJECT = "your-org_your-repo"

def fetch(token, org, project_key):
    resp = requests.get(
        "https://sonarcloud.io/api/measures/component",
        params={
            "component":  project_key,
            "metricKeys": ",".join(SONAR_METRICS),
            "organization": org,
        },
        auth=(token, ""),
        timeout=30,
    )
    if resp.status_code == 401:
        print(f"\n{RED}401 Unauthorized — token is invalid or expired.{RESET}")
        print("Generate a new one at: https://sonarcloud.io/account/security\n")
        sys.exit(1)
    if resp.status_code == 404:
        print(f"\n{RED}404 Not Found — project key '{project_key}' not found in org '{org}'.{RESET}")
        print("Check the project key in SonarCloud → your project → Project Settings.\n")
        sys.exit(1)
    resp.raise_for_status()
    return resp.json()


def load_config(path: str = DEFAULT_CONFIG_PATH):
    cfg = _load_config(path, required=False)
    return cfg or None


def main():
    parser = argparse.ArgumentParser(description="Preview SonarCloud → LinearB metric mapping")
    parser.add_argument("--token",   help="SonarCloud token (overrides config.yaml)")
    parser.add_argument("--org",     help="SonarCloud org key (overrides config.yaml)")
    parser.add_argument("--project", help="SonarCloud project key (overrides config.yaml)")
    parser.add_argument("--repo",    help="GitHub repo URL (overrides config.yaml)")
    parser.add_argument("--json",    action="store_true", help="Output raw JSON payloads instead of table")
    add_config_argument(parser)
    args = parser.parse_args()

    # Load from the config file if not passed as args
    cfg = load_config(args.config)
    sonar_cfg = (cfg or {}).get("connectors", {}).get("sonarqube", {})
    repo_map  = sonar_cfg.get("repo_map", {})

    token   = args.token   or sonar_cfg.get("token",        "")
    org     = args.org     or sonar_cfg.get("organization", "")
    project = args.project or (list(repo_map.keys())[0] if repo_map else "")
    repo    = args.repo    or (list(repo_map.values())[0] if repo_map else "")

    if not token or token.startswith("YOUR_"):
        print(f"\n{RED}No token found.{RESET}")
        print("Either fill in config.yaml or run:")
        print("  python preview_mapping.py --token YOUR_TOKEN\n")
        sys.exit(1)

    if not project or project == PLACEHOLDER_PROJECT:
        print(f"\n{RED}No project key found.{RESET}")
        print("Either add a repo_map entry in config.yaml or run:")
        print("  python preview_mapping.py --project your-org_your-repo\n")
        sys.exit(1)

    if not org or org == PLACEHOLDER_ORG:
        print(f"\n{RED}No SonarCloud organization found.{RESET}")
        print("Either set connectors.sonarqube.organization in config.yaml or run:")
        print("  python preview_mapping.py --org your-org\n")
        sys.exit(1)

    print(f"\n{BOLD}Fetching from SonarCloud...{RESET}")
    print(f"  Org:     {org}")
    print(f"  Project: {project}")
    print(f"  Repo:    {repo or '(not set)'}\n")

    data      = fetch(token, org, project)
    component = data.get("component", {})
    measures  = component.get("measures", [])
    proj_name = component.get("name", project)

    by_key = {m["metric"]: m.get("value") for m in measures}

    timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]

    # ── JSON mode ──────────────────────────────────────────────────────────────
    if args.json:
        payloads = []
        for k in SONAR_METRICS:
            val = by_key.get(k)
            if val is None:
                continue
            tags = {"project_key": project, "project_name": proj_name, "organization": org}
            if k.endswith("_rating"):
                tags["rating_label"] = RATING_LABELS.get(val, val)
            prefix = METRIC_UNIT_PREFIX.get(k, "value")
            tags["unit"] = prefix
            payloads.append({
                "source":      "sonarcloud",
                "timestamp":   timestamp,
                "metric_name": f"sonar_{prefix}_{k}",
                "value":       val,
                "entity":      {"repo_url": repo},
                "tags":        tags,
            })
        print(json.dumps(payloads, indent=2))
        return

    # ── Table mode ─────────────────────────────────────────────────────────────
    print(f"{BOLD}Project: {proj_name}{RESET}  {DIM}({project}){RESET}\n")

    col_w = [32, 36, 14, 28]
    header = (
        f"{'SonarCloud key':<{col_w[0]}}"
        f"{'LinearB metric_name':<{col_w[1]}}"
        f"{'Value':<{col_w[2]}}"
        f"{'Description':<{col_w[3]}}"
    )
    divider = "─" * sum(col_w)

    print(f"{BOLD}{header}{RESET}")
    print(divider)

    mapped = 0
    missing = 0
    for k in SONAR_METRICS:
        val = by_key.get(k)
        prefix  = METRIC_UNIT_PREFIX.get(k, "value")
        lb_name = f"sonar_{prefix}_{k}"

        if val is not None:
            mapped += 1
            display_val = val
            if k.endswith("_rating"):
                display_val = f"{val} ({RATING_LABELS.get(val, '?')})"
            elif k in ("duplicated_lines_density", "coverage", "sqale_debt_ratio"):
                try:
                    display_val = f"{float(val):.1f}%"
                except ValueError:
                    pass
            status = f"{GREEN}✓{RESET}"
            val_col = f"{CYAN}{display_val:<12}{RESET}"
        else:
            missing += 1
            status = f"{YELLOW}—{RESET}"
            val_col = f"{DIM}{'no data':<12}{RESET}"

        desc = DESCRIPTIONS.get(k, "")
        print(
            f"{status} {k:<{col_w[0]-2}}"
            f"{BOLD}{lb_name:<{col_w[1]}}{RESET}"
            f"{val_col}"
            f"{DIM}{desc}{RESET}"
        )

    print(divider)
    print(f"\n  {GREEN}✓ {mapped} metrics will be pushed to LinearB{RESET}")
    if missing:
        print(f"  {YELLOW}— {missing} metrics have no value (skipped){RESET}")
    print(f"\n  Entity mapping:  repo_url → {repo or '(set --repo to configure)'}")
    print(f"  Source tag:      sonarcloud")
    print(f"  Timestamp:       {timestamp}")

    print(f"\n{DIM}Run with --json to see full LinearB API payloads.{RESET}\n")


if __name__ == "__main__":
    main()
