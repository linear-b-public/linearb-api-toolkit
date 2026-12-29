import requests
import logging
from base.connector import BaseConnector

logger = logging.getLogger(__name__)

# All SonarCloud metrics we pull.
# Add or remove entries here to change what gets sent to LinearB.
SONAR_METRICS = [
    "bugs",                       # → sonar_issues_bugs
    "vulnerabilities",            # → sonar_issues_vulnerabilities
    "security_hotspots",          # → sonar_issues_security_hotspots
    "code_smells",                # → sonar_issues_code_smells
    "duplicated_lines_density",   # → sonar_pct_duplicated_lines_density
    "coverage",                   # → sonar_pct_coverage
    "reliability_rating",         # → sonar_score_reliability_rating
    "security_rating",            # → sonar_score_security_rating
    "sqale_rating",               # → sonar_score_sqale_rating
    "sqale_debt_ratio",           # → sonar_pct_sqale_debt_ratio
    "ncloc",                      # → sonar_lines_ncloc
]

# Unit type prefix — drives the metric_name in LinearB so the unit
# is visible in the dropdown without any extra config.
#   sonar_issues_*  → unit: Issues,      aggregation: Last value
#   sonar_pct_*     → unit: %,           aggregation: Average
#   sonar_score_*   → unit: Score,       aggregation: Last value
#   sonar_lines_*   → unit: Code lines,  aggregation: Last value
METRIC_UNIT_PREFIX = {
    "bugs":                     "issues",
    "vulnerabilities":          "issues",
    "security_hotspots":        "issues",
    "code_smells":              "issues",
    "duplicated_lines_density": "pct",
    "coverage":                 "pct",
    "reliability_rating":       "score",
    "security_rating":          "score",
    "sqale_rating":             "score",
    "sqale_debt_ratio":         "pct",
    "ncloc":                    "lines",
}

# SonarCloud rating values decode (for reference / tagging)
RATING_LABELS = {"1": "A", "2": "B", "3": "C", "4": "D", "5": "E"}


class SonarConnector(BaseConnector):
    """
    Pulls metrics from SonarCloud and pushes them to LinearB
    as external custom metrics.

    config keys (from config.yaml → connectors.sonarcloud):
      token        : SonarCloud user token
      organization : SonarCloud org key (e.g. "acme")
      url          : base URL (default: https://sonarcloud.io; override for self-hosted SonarQube)
      repo_map     : dict of {sonar_project_key: github_repo_url}
    """

    SOURCE_NAME = "sonarcloud"

    def fetch_metrics(self) -> list:
        """
        Calls SonarCloud API for each project in repo_map.
        Returns a flat list of raw measure dicts, each tagged with repo_url.
        """
        token = self.config["token"]
        org = self.config["organization"]
        repo_map = self.config.get("repo_map", {})
        base_url = self.config.get("url", "https://sonarcloud.io").rstrip("/")

        if not repo_map:
            logger.warning("[sonarcloud] repo_map is empty — nothing to fetch")
            return []

        results = []
        for project_key, repo_url in repo_map.items():
            logger.info(f"  Fetching: {project_key}")
            try:
                resp = requests.get(
                    f"{base_url}/api/measures/component",
                    params={
                        "component":  project_key,
                        "metricKeys": ",".join(SONAR_METRICS),
                        "organization": org,
                    },
                    auth=(token, ""),
                    timeout=30,
                )
                resp.raise_for_status()
                data = resp.json()

                if "errors" in data:
                    logger.error(
                        f"  ✗ SonarCloud API error for {project_key}: {data['errors']}"
                    )
                    continue

                component = data.get("component", {})
                measures = component.get("measures", [])
                project_name = component.get("name", project_key)

                for measure in measures:
                    # SonarCloud may return bestValue=true with no actual value
                    value = measure.get("value")
                    if value is None:
                        logger.debug(
                            f"  Skipping {measure['metric']} for {project_key} — no value"
                        )
                        continue

                    results.append({
                        "repo_url":     repo_url,
                        "project_key":  project_key,
                        "project_name": project_name,
                        "org":          org,
                        "metric":       measure["metric"],
                        "value":        value,
                    })

            except requests.HTTPError as e:
                status = e.response.status_code if e.response else "?"
                logger.error(
                    f"  ✗ SonarCloud API error [{status}] for {project_key}: {e.response.text[:200]}"
                )
            except Exception as e:
                logger.error(f"  ✗ Unexpected error fetching {project_key}: {e}")

        return results

    def transform(self, raw: list) -> list:
        """
        Converts SonarCloud measures into LinearB metric payloads.

        Naming convention: sonar_<unit>_<metric_key>
          e.g. sonar_issues_bugs, sonar_pct_coverage, sonar_score_reliability_rating

        The unit segment makes the metric type self-evident in LinearB's
        dropdown — no guessing whether to set units to % or Issues.
        """
        payloads = []
        for r in raw:
            unit_prefix = METRIC_UNIT_PREFIX.get(r["metric"], "value")
            metric_name = f"sonar_{unit_prefix}_{r['metric']}"
            tags = {
                "project_key":  r["project_key"],
                "project_name": r["project_name"],
                "organization": r["org"],
                "unit":         unit_prefix,
            }

            # For rating metrics, add a human-readable tag (A/B/C/D/E)
            if r["metric"].endswith("_rating"):
                tags["rating_label"] = RATING_LABELS.get(r["value"], r["value"])

            payloads.append({
                "metric_name": metric_name,
                "value":       float(r["value"]),
                "entity":      {"repo_url": r["repo_url"]},
                "tags":        tags,
            })

        return payloads
