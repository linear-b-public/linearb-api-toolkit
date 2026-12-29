"""
LinearB Measurements V2 API
https://docs.linearb.io/api-measurements-v2/

Endpoints
─────────
  POST /api/v2/measurements          retrieve metrics in JSON
  POST /api/v2/measurements/export   generate CSV/JSON report → S3 download link

group_by options:    organization | team | unified_user | repository |
                     label | coding_assistant | ai_review | agentic_pr
roll_up options:     1d | 2d | 1w | 1mo | custom

Metric name examples (pass to requested_metrics as {"name": ..., "agg": ...}):
  branch.computed.cycle_time   (agg: p75, p50, p90, avg)
  releases.count
  branch.coding_time           (agg: p75 …)
  branch.pickup_time           (agg: p75 …)
  pr.review_depth
  commit.new_work_pct
"""

from __future__ import annotations

import logging

from .client import LinearBClient

logger = logging.getLogger(__name__)


class MeasurementsAPI:
    PATH        = "/api/v2/measurements"
    EXPORT_PATH = "/api/v2/measurements/export"
    MAX_LIMIT   = 100   # API default is 20 and caps at 100 (silent null cells beyond it)

    def __init__(self, client: LinearBClient):
        self.client = client

    def query(
        self,
        requested_metrics: list[dict],
        group_by: str = "organization",
        time_ranges: list[dict] = None,
        roll_up: str = "1w",
        team_ids: list[int] = None,
        repository_ids: list[int] = None,
        unified_user_ids: list[int] = None,
        limit: int = MAX_LIMIT,
        offset: int = None,
        return_no_data: bool = False,
    ) -> list[dict]:
        """
        Fetch metrics in JSON format.

        requested_metrics: [{"name": "branch.computed.cycle_time", "agg": "p75"}, ...]
        time_ranges:       [{"after": "yyyy-mm-dd", "before": "yyyy-mm-dd"}, ...]
        """
        body = {
            "requested_metrics": requested_metrics,
            "group_by":          group_by,
            "roll_up":           roll_up,
            "return_no_data":    return_no_data,
        }
        if time_ranges:
            body["time_ranges"] = time_ranges
        if team_ids:
            body["team_ids"] = team_ids
        if repository_ids:
            body["repository_ids"] = repository_ids
        if unified_user_ids:
            body["unified_user_ids"] = unified_user_ids
        if limit is not None:
            body["limit"] = limit
        if offset is not None:
            body["offset"] = offset
        # Read-only query: safe to re-send on 502/504
        return self.client.post(self.PATH, json=body, idempotent=True)

    def query_all(self, requested_metrics: list[dict], **kwargs) -> list[dict]:
        """
        Like query(), but walks offset until every time range is complete, so
        results are never silently truncated at the 100-group limit.

        Stops only when a page returns zero rows across all time ranges — never
        on a short page, since the server may cap rows below `limit`. Offset
        advances by the most rows any range returned on the page.

        Returns the same shape as query(): [{"after", "before", "metrics": [...]}, ...]
        with each time range's metrics concatenated across pages.
        """
        kwargs.pop("offset", None)
        limit = min(int(kwargs.pop("limit", None) or self.MAX_LIMIT), self.MAX_LIMIT)
        merged: dict[tuple, dict] = {}
        order: list[tuple] = []
        offset = 0
        previous_page = None
        while True:
            page = self.query(requested_metrics, limit=limit, offset=offset, **kwargs)
            ranges = page.get("items", []) if isinstance(page, dict) else (page or [])
            if repr(ranges) == previous_page:
                logger.warning(f"  ⚠ measurements returned the same page for offset {offset} — "
                               "stopping to avoid an infinite loop")
                break
            previous_page = repr(ranges)
            longest = 0
            for r in ranges:
                key = (r.get("after"), r.get("before"))
                if key not in merged:
                    merged[key] = {**r, "metrics": []}
                    order.append(key)
                rows = r.get("metrics") or []
                merged[key]["metrics"].extend(rows)
                longest = max(longest, len(rows))
            if longest == 0:
                break
            offset += longest
        result = [merged[k] for k in order]
        nulls = sum(
            1 for r in result for row in r["metrics"]
            if isinstance(row, dict) and any(v is None for v in row.values())
        )
        if nulls:
            logger.warning(f"  ⚠ {nulls} measurement row(s) contain null values — "
                           "check the time range and requested metrics")
        return result

    def export(
        self,
        requested_metrics: list[dict],
        file_format: str = "csv",
        **kwargs,
    ) -> str:
        """
        Export metrics to a file (CSV or JSON) stored in S3.
        Returns the download URL (valid for 2 days).
        All kwargs accepted by query() are supported here too.
        """
        body = {"requested_metrics": requested_metrics, **kwargs}
        data = self.client.post(
            self.EXPORT_PATH + f"?file_format={file_format}",
            json=body,
        )
        return data.get("report_url", "")
