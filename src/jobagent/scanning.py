from __future__ import annotations

import json
import subprocess
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from jobagent.config import resolve_path
from jobagent.constants import MICROSOFT_JOB_PAGE, MICROSOFT_SEARCH_URL, USER_AGENT
from jobagent.models import AgentError


def http_get_text(url: str, *, timeout: int = 20) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            data = response.read()
        return data.decode("utf-8", errors="replace")
    except Exception as urllib_exc:
        # Some macOS Python installs do not trust the same local certificate
        # chain as system curl. Fall back to curl before declaring the source down.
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


def fetch_microsoft_page_content(position_id: str) -> str:
    """Fetch the public job page HTML for salary/skill enrichment. Returns raw text."""
    url = MICROSOFT_JOB_PAGE.format(position_id=urllib.parse.quote(position_id))
    try:
        return http_get_text(url, timeout=20)
    except Exception as exc:  # noqa: BLE001
        return f"Unable to fetch public job page for enrichment: {exc}"


def microsoft_search(config: dict[str, Any]) -> list[dict[str, Any]]:
    """Query the Microsoft Careers API and return deduplicated raw position dicts."""
    source_cfg = config["sources"]["microsoft"]
    positions: dict[str, dict[str, Any]] = {}
    for query in source_cfg.get("queries", []):
        for location in source_cfg.get("locations", []):
            for page in range(int(source_cfg.get("max_pages_per_query", 1))):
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
    return list(positions.values())


def lead_file_jobs(config: dict[str, Any], config_path: Path) -> list[dict[str, Any]]:
    """Read enabled entries from the manual job-leads JSON file."""
    source_cfg = config.get("sources", {}).get("lead_file", {})
    if not source_cfg.get("enabled", False):
        return []
    root = config_path.resolve().parents[1]
    lead_path = resolve_path(source_cfg.get("path", "configs/job-leads.json"), base=root)
    if not lead_path.exists():
        return []
    with lead_path.open("r", encoding="utf-8") as handle:
        payload = json.load(handle)
    return [job for job in payload.get("jobs", []) if job.get("enabled", True)]
