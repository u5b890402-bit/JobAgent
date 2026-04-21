from __future__ import annotations

import datetime as dt
import json
import re
import subprocess
import time
import urllib.parse
import urllib.request
from dataclasses import replace
from pathlib import Path
from typing import Any

from jobagent.config import resolve_path
from jobagent.constants import MICROSOFT_APPLY_URL, MICROSOFT_JOB_PAGE, MICROSOFT_SEARCH_URL, USER_AGENT
from jobagent.models import AgentError, RawJob, Source


# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------

def http_get_text(url: str, *, timeout: int = 20) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            data = response.read()
        return data.decode("utf-8", errors="replace")
    except Exception as urllib_exc:
        try:
            result = subprocess.run(
                ["curl", "-fsSL", "--max-time", str(timeout), "-A", USER_AGENT, url],
                check=True,
                text=True,
                capture_output=True,
            )
            return result.stdout
        except Exception as curl_exc:
            raise AgentError(f"Unable to fetch {url}: urllib={urllib_exc}; curl={curl_exc}") from curl_exc


def http_get_json(url: str, *, timeout: int = 20) -> dict[str, Any]:
    return json.loads(http_get_text(url, timeout=timeout))


def source_issue_message(source: str, exc: Exception) -> str:
    text = str(exc)
    if "nodename nor servname provided" in text or "exit status 6" in text:
        return f"{source} search is unavailable because DNS/network access failed."
    if "timed out" in text or "exit status 28" in text:
        return f"{source} search timed out."
    return f"{source} search failed: {text}"


def _parse_ts(value: Any) -> str | None:
    if not value:
        return None
    try:
        return dt.datetime.fromtimestamp(int(value), tz=dt.UTC).date().isoformat()
    except (TypeError, ValueError, OSError):
        return None


# ---------------------------------------------------------------------------
# Raw job fetching
# ---------------------------------------------------------------------------

def fetch_raw_job(job: RawJob) -> RawJob:
    """Enrich a RawJob with full page content fetched from job.url.

    Returns the job unchanged if content is already populated.
    Future implementation: LLM-driven browser to extract structured details.
    """
    if job.content is not None:
        return job
    try:
        content = http_get_text(job.url)
    except Exception:
        content = ""
    return replace(job, content=content)


# ---------------------------------------------------------------------------
# Source fetchers
# ---------------------------------------------------------------------------

def microsoft_search(source: Source) -> list[RawJob]:
    """Query the Microsoft Careers API and return deduplicated RawJob list."""
    positions: dict[str, dict[str, Any]] = {}
    for query in source.queries:
        for location in source.locations:
            for page in range(int(source.params.get("max_pages_per_query", 1))):
                params = {
                    "domain": "microsoft.com",
                    "query": query,
                    "location": location,
                    "start": str(page * 10),
                    "sort_by": "Most_recent",
                }
                url = f"{MICROSOFT_SEARCH_URL}?{urllib.parse.urlencode(params)}"
                payload = http_get_json(url)
                for position in payload.get("data", {}).get("positions", []):
                    positions[str(position.get("id"))] = position
                time.sleep(0.2)

    result = []
    for pid, pos in positions.items():
        locs = [str(item) for item in pos.get("standardizedLocations") or []]
        result.append(RawJob(
            url=MICROSOFT_JOB_PAGE.format(position_id=pid),
            apply_url=MICROSOFT_APPLY_URL.format(position_id=pid),
            source_name=source.name,
            title=str(pos.get("name") or ""),
            company="Microsoft",
            locations=locs,
            posted_at=_parse_ts(pos.get("postedTs")),
            extra={"position_id": pid, "display_id": pos.get("displayJobId")},
        ))
    return result


def lead_file_jobs(source: Source, config_path: Path) -> list[RawJob]:
    """Read enabled entries from the manual job-leads JSON file."""
    if not source.path:
        return []
    root = config_path.resolve().parents[1]
    lead_path = resolve_path(source.path, base=root)
    if not lead_path.exists():
        return []
    with lead_path.open("r", encoding="utf-8") as handle:
        payload = json.load(handle)

    result = []
    for entry in payload.get("jobs", []):
        if not entry.get("enabled", True):
            continue
        company = str(entry.get("company") or "Unknown")
        locs = list(entry.get("locations") or ([entry["location"]] if entry.get("location") else []))
        pid = entry.get("id") or re.sub(r"[^a-zA-Z0-9]+", "-", f"{company}-{entry.get('title', '')}").strip("-").lower()
        rating = entry.get("glassdoor_rating")
        result.append(RawJob(
            url=str(entry.get("url") or ""),
            apply_url=entry.get("apply_url"),
            source_name=source.name,
            title=str(entry.get("title") or ""),
            company=company,
            locations=locs,
            content=entry.get("content"),   # None if absent → fetch_raw_job will retrieve it
            salary_lower=entry.get("salary_lower"),
            salary_upper=entry.get("salary_upper"),
            glassdoor_rating=float(rating) if rating is not None else None,
            extra={"position_id": pid},
        ))
    return result
