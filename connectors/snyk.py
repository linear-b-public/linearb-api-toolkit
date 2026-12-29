import requests
import logging
from base.connector import BaseConnector

logger = logging.getLogger(__name__)


class SnykConnector(BaseConnector):
    """
    Snyk connector — pulls issue counts by severity and pushes to LinearB.

    config keys (from config.yaml → connectors.snyk):
      token    : Snyk API token
      org_id   : Snyk organization ID
      repo_map : dict of {snyk_project_id: github_repo_url}

    Status: stub — implement fetch_metrics() once Snyk access is available.
    """

    SOURCE_NAME = "snyk"
    SNYK_API_URL = "https://api.snyk.io/rest"
    SNYK_API_VERSION = "2024-01-23"

    def fetch_metrics(self) -> list:
        token = self.config["token"]
        org_id = self.config["org_id"]
        repo_map = self.config.get("repo_map", {})
        results = []

        for project_id, repo_url in repo_map.items():
            logger.info(f"  Fetching Snyk issues: {project_id}")
            try:
                resp = requests.get(
                    f"{self.SNYK_API_URL}/orgs/{org_id}/issues",
                    params={
                        "project_id": project_id,
                        "version":    self.SNYK_API_VERSION,
                        "limit":      1000,
                    },
                    headers={"Authorization": f"token {token}"},
                    timeout=30,
                )
                resp.raise_for_status()
                issues = resp.json().get("data", [])

                severity_counts = {"critical": 0, "high": 0, "medium": 0, "low": 0}
                for issue in issues:
                    sev = (
                        issue.get("attributes", {})
                        .get("effective_severity_level", "low")
                        .lower()
                    )
                    if sev in severity_counts:
                        severity_counts[sev] += 1

                for severity, count in severity_counts.items():
                    results.append({
                        "repo_url":   repo_url,
                        "project_id": project_id,
                        "severity":   severity,
                        "value":      str(count),
                    })

            except Exception as e:
                logger.error(f"  ✗ Snyk fetch error for {project_id}: {e}")

        return results

    def transform(self, raw: list) -> list:
        return [
            {
                "metric_name": f"snyk_issues_{r['severity']}",
                "value":       r["value"],
                "entity":      {"repo_url": r["repo_url"]},
                "tags":        {"project_id": r["project_id"]},
            }
            for r in raw
        ]
