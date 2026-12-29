#!/usr/bin/env python3
"""
LinearB Connector Framework — Entry point

Execution modes
───────────────
  auto  (default)  config.yaml is the base; env vars silently override secrets
                   when present. Works for local dev and CI without any changes.
  local            config.yaml only. Env vars are ignored entirely.
                   Use this when you want a fully self-contained local run.
  ci               Env vars are required for secrets (LINEARB_API_KEY must be
                   set). config.yaml is still read for non-sensitive fields
                   (repo_map, enabled flags, org). Intended for GitHub Actions.

Usage
─────
  python run.py                              # auto mode, all enabled connectors
  python run.py --connector sonarqube        # single connector
  python run.py --dry-run                    # fetch + transform, no push
  python run.py --mode ci                    # enforce env-var secrets (CI)
  python run.py --mode local                 # config.yaml only (ignore env)
  python run.py --config acme.yaml           # use a per-customer config file

Secrets resolved from environment variables
───────────────────────────────────────────
  LINEARB_API_KEY        LinearB API key
  SONAR_TOKEN            SonarCloud / SonarQube token
  SNYK_TOKEN             Snyk API token
  SNYK_ORG_ID            Snyk organization ID
  JENKINS_URL            Jenkins base URL
  JENKINS_USER           Jenkins username
  JENKINS_TOKEN          Jenkins API token

Add a new connector
───────────────────
  1. Create connectors/<name>.py — subclass BaseConnector
  2. Import it below and add to CONNECTOR_REGISTRY
  3. Add config block in config.yaml
  4. Map any new secrets in toolkit_config.SECRET_ENV_MAP
"""

import argparse
import logging
import os
import sys
from toolkit_config import (  # noqa: F401  (re-exported for callers/tests)
    _SECRET_ENV_MAP, _set_nested, add_config_argument, load_config, resolve_secrets,
)
from connectors.sonar import SonarConnector
from connectors.snyk import SnykConnector
from connectors.jenkins import JenkinsConnector

# ── Registry ──────────────────────────────────────────────────────────────────
CONNECTOR_REGISTRY = {
    "sonarqube": SonarConnector,
    "snyk":      SnykConnector,
    "jenkins":   JenkinsConnector,
}

# ── Logging ───────────────────────────────────────────────────────────────────
from toolkit_logging import setup_logging

setup_logging()
logger = logging.getLogger(__name__)

# ── Dry-run wrapper ───────────────────────────────────────────────────────────
class DryRunConnector:
    """Wraps a connector and skips the push step."""
    def __init__(self, connector):
        self._c = connector

    def run(self):
        raw = self._c.fetch_metrics()
        payloads = self._c.transform(raw)
        logger.info(f"[DRY RUN] Would push {len(payloads)} payloads:")
        for p in payloads:
            logger.info(f"  → {p['metric_name']} = {p['value']}  entity:{p.get('entity')}")
        return {"success": len(payloads), "failed": 0}


# ── Main ──────────────────────────────────────────────────────────────────────
def main():
    parser = argparse.ArgumentParser(
        description="LinearB Connector Framework",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--connector", "-c",
        help="Run a specific connector only (sonarqube | snyk | jenkins)",
    )
    parser.add_argument(
        "--dry-run", "-n",
        action="store_true",
        help="Fetch and transform but do not push to LinearB",
    )
    parser.add_argument(
        "--mode", "-m",
        choices=["auto", "local", "ci"],
        default="auto",
        help=(
            "Execution mode: "
            "'auto' = config.yaml + env var overlay (default); "
            "'local' = config.yaml only; "
            "'ci' = env vars required for secrets (GitHub Actions)"
        ),
    )
    add_config_argument(parser)
    args = parser.parse_args()

    cfg = load_config(args.config)

    cfg = resolve_secrets(cfg, args.mode)

    linearb_key = cfg.get("linearb_api_key", "")
    if not linearb_key or linearb_key.startswith("YOUR_"):
        logger.error("linearb_api_key is not set — aborting")
        sys.exit(1)

    overall_success, overall_failed = 0, 0

    for name, connector_class in CONNECTOR_REGISTRY.items():
        if args.connector and name != args.connector:
            continue

        connector_cfg = cfg.get("connectors", {}).get(name, {})
        if not connector_cfg.get("enabled", False):
            logger.info(f"[{name}] Skipped (disabled in config.yaml)")
            continue

        connector = connector_class(config=connector_cfg, linearb_api_key=linearb_key)

        if args.dry_run:
            connector = DryRunConnector(connector)

        try:
            summary = connector.run()
            overall_success += summary.get("success", 0)
            overall_failed += summary.get("failed", 0)
        except Exception as e:
            logger.error(f"[{name}] Fatal error: {e}")
            overall_failed += 1

    logger.info(
        f"\nAll done — {overall_success} metrics pushed, {overall_failed} failed"
    )
    if overall_failed > 0:
        sys.exit(1)


if __name__ == "__main__":
    main()
