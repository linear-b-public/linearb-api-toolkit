from abc import ABC, abstractmethod
from datetime import datetime, timezone
import requests
import logging

logger = logging.getLogger(__name__)


class BaseConnector(ABC):
    """
    Abstract base for all LinearB external metric connectors.

    To add a new tool:
      1. Subclass this in connectors/<toolname>.py
      2. Set SOURCE_NAME = "your_tool"
      3. Implement fetch_metrics() and transform()
      4. Register in run.py
    """

    SOURCE_NAME: str = "unknown"

    def __init__(self, config: dict, linearb_api_key: str):
        self.config = config
        self.linearb_api_key = linearb_api_key
        self.linearb_url = "https://public-api.linearb.io/api/v1/report/metric"

    @abstractmethod
    def fetch_metrics(self) -> list:
        """
        Pull raw data from the source tool.
        Returns a list of raw dicts — shape is connector-specific.
        """
        pass

    @abstractmethod
    def transform(self, raw: list) -> list:
        """
        Convert raw source data into LinearB-ready payloads.
        Each payload must include: metric_name, value, entity.
        Optional fields: source, timestamp, tags.
        """
        pass

    def push(self, payloads: list) -> dict:
        """
        Shared push logic — all connectors use this unchanged.
        Returns a summary dict with success/failure counts.
        """
        timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
        success, failed = 0, 0

        for payload in payloads:
            payload.setdefault("timestamp", timestamp)
            payload.setdefault("source", self.SOURCE_NAME)
            try:
                resp = requests.post(
                    self.linearb_url,
                    json=payload,
                    headers={
                        "x-api-key": self.linearb_api_key,
                        "Content-Type": "application/json",
                    },
                    timeout=30,
                )
                resp.raise_for_status()
                uuid = resp.json().get("metric_uuid", "n/a")
                logger.info(
                    f"  ✓ {payload['metric_name']} = {payload['value']}  →  uuid:{uuid}"
                )
                success += 1
            except requests.HTTPError as e:
                body = e.response.text[:200] if e.response else ""
                logger.error(
                    f"  ✗ HTTP {e.response.status_code}: {payload['metric_name']} — {body}"
                )
                failed += 1
            except Exception as e:
                logger.error(f"  ✗ Push error: {payload['metric_name']} — {e}")
                failed += 1

        return {"success": success, "failed": failed}

    def run(self) -> dict:
        """Orchestrates fetch → transform → push. Returns summary."""
        logger.info(f"[{self.SOURCE_NAME}] Starting sync...")
        try:
            raw = self.fetch_metrics()
            logger.info(f"[{self.SOURCE_NAME}] Fetched {len(raw)} raw records")
            payloads = self.transform(raw)
            logger.info(f"[{self.SOURCE_NAME}] Transformed to {len(payloads)} payloads")
            summary = self.push(payloads)
            logger.info(
                f"[{self.SOURCE_NAME}] Done — "
                f"{summary['success']} pushed, {summary['failed']} failed"
            )
            return summary
        except Exception as e:
            logger.error(f"[{self.SOURCE_NAME}] Sync aborted: {e}")
            raise
