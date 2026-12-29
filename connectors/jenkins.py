import requests
import logging
from base.connector import BaseConnector

logger = logging.getLogger(__name__)


class JenkinsConnector(BaseConnector):
    """
    Jenkins connector — pulls build success rate and duration per job.

    config keys (from config.yaml → connectors.jenkins):
      url      : Jenkins base URL (e.g. https://jenkins.example.com)
      user     : Jenkins username
      token    : Jenkins API token
      repo_map : dict of {jenkins_job_name: github_repo_url}

    Status: stub — implement fetch_metrics() once Jenkins access is available.
    """

    SOURCE_NAME = "jenkins"

    def fetch_metrics(self) -> list:
        base_url = self.config["url"].rstrip("/")
        user = self.config["user"]
        token = self.config["token"]
        repo_map = self.config.get("repo_map", {})
        results = []

        for job_name, repo_url in repo_map.items():
            logger.info(f"  Fetching Jenkins job: {job_name}")
            try:
                resp = requests.get(
                    f"{base_url}/job/{job_name}/api/json",
                    params={"tree": "builds[result,duration,timestamp]{0,20}"},
                    auth=(user, token),
                    timeout=30,
                )
                resp.raise_for_status()
                builds = resp.json().get("builds", [])

                if not builds:
                    continue

                completed = [b for b in builds if b.get("result") in ("SUCCESS", "FAILURE", "UNSTABLE")]
                if completed:
                    success_rate = round(
                        sum(1 for b in completed if b["result"] == "SUCCESS")
                        / len(completed)
                        * 100,
                        2,
                    )
                    avg_duration_min = round(
                        sum(b.get("duration", 0) for b in completed)
                        / len(completed)
                        / 60000,
                        2,
                    )
                    results.append({
                        "repo_url":   repo_url,
                        "job_name":   job_name,
                        "metric":     "build_success_rate",
                        "value":      str(success_rate),
                    })
                    results.append({
                        "repo_url":   repo_url,
                        "job_name":   job_name,
                        "metric":     "build_avg_duration_min",
                        "value":      str(avg_duration_min),
                    })

            except Exception as e:
                logger.error(f"  ✗ Jenkins fetch error for {job_name}: {e}")

        return results

    def transform(self, raw: list) -> list:
        return [
            {
                "metric_name": f"jenkins_{r['metric']}",
                "value":       r["value"],
                "entity":      {"repo_url": r["repo_url"]},
                "tags":        {"job_name": r["job_name"]},
            }
            for r in raw
        ]
