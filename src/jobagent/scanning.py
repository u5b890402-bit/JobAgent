from __future__ import annotations

import json
import re
import subprocess
import urllib.parse
import urllib.request
from dataclasses import replace
from pathlib import Path
from typing import Any

from jobagent.config import resolve_path
from jobagent.constants import MICROSOFT_APPLY_URL, MICROSOFT_JOB_PAGE, USER_AGENT
from jobagent.models import Action, AgentError, Perception, RawJob, Source


# ---------------------------------------------------------------------------
# HTTP helpers (retained for non-browser fallback use)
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
    if "optional browser/LLM dependencies are not installed" in text:
        return f"{source} search is unavailable because optional browser/LLM dependencies are not installed."
    return f"{source} search failed: {text}"


# ---------------------------------------------------------------------------
# Query source: LLM-driven browser scan
# ---------------------------------------------------------------------------

_QUERY_MAX_ITERATIONS = 20   # pagination/scroll safety limit for query sources
_EXTRACT_MAX_ITERATIONS = 10  # scroll/click safety limit for detail extraction


def _url_base(url: str) -> str:
    """Return the URL without query parameters (scheme + host + path)."""
    p = urllib.parse.urlparse(url)
    return f"{p.scheme}://{p.netloc}{p.path}"



def _is_microsoft_source(source: Source) -> bool:
    search_url = (source.search_url or "").lower()
    return source.name.lower() == "microsoft" or "careers.microsoft.com" in search_url


def query_source_jobs(source: Source, config: Any, config_path: Path) -> tuple[list[RawJob], list[str]]:
    """Browse source.search_url with the LLM agent to collect up to 10 jobs with full details.

    The agent navigates between listing and detail pages, collecting structured fields
    and descriptions in a single session. Returns (fully-enriched RawJob objects, problems).
    """
    if not source.search_url:
        raise AgentError(f"Source '{source.name}' has no search_url configured.")

    try:
        from jobagent.browser import browser_context, capture_page_state, execute_scan_action
        from jobagent.llm import ask_llm_to_scan_jobs, make_client
    except ModuleNotFoundError as exc:
        if _is_microsoft_source(source):
            try:
                http_get_text(source.search_url)
            except Exception as network_exc:  # noqa: BLE001
                raise AgentError(str(network_exc)) from network_exc
        raise AgentError(
            "optional browser/LLM dependencies are not installed for interactive query scanning"
        ) from exc

    client, model = make_client(config)
    pw, context = browser_context(config, config_path)
    try:
        page = context.new_page()
        page.goto(source.search_url, wait_until="domcontentloaded")
        # collected maps url → dict of fields (mutable, accumulates across iterations)
        collected: dict[str, dict] = {}
        all_problems: list[str] = []
        history: list[Perception | Action] = []
        plan: dict | None = None

        for _ in range(_QUERY_MAX_ITERATIONS):
            page.wait_for_timeout(1500)
            aria, screenshot_b64 = capture_page_state(page)

            job_updates, next_action, selector, value, problems, plan, page_summary = ask_llm_to_scan_jobs(
                aria, screenshot_b64, page.url, source.name, client, model,
                history=history, job_data=collected, plan=plan,
            )
            all_problems.extend(problems)
            history.append(Perception(page_url=page.url, summary=page_summary))
            history.append(Action(
                next_action=next_action, selector=selector, value=value,
                description=f"Updated {len(job_updates)} job(s) from this view.",
            ))
            for job_dict in job_updates:
                url = job_dict.get("url", "").strip()
                if not url:
                    continue
                existing = collected.setdefault(url, {})
                for field in ("title", "company", "apply_url", "salary_lower", "salary_upper",
                              "glassdoor_rating", "posted_at"):
                    if job_dict.get(field) and not existing.get(field):
                        existing[field] = job_dict[field]
                locs = job_dict.get("locations")
                if locs and not existing.get("locations"):
                    existing["locations"] = [locs] if isinstance(locs, str) else list(locs)
                if job_dict.get("content") and not existing.get("content"):
                    existing["content"] = job_dict["content"]

            if execute_scan_action(page, next_action, selector, value):
                break

        result: list[RawJob] = []
        for url, fields in collected.items():
            apply_url = fields.get("apply_url")
            if not apply_url and MICROSOFT_JOB_PAGE.split("{")[0] in url:
                pid = url.rstrip("/").split("/")[-1]
                apply_url = MICROSOFT_APPLY_URL.format(position_id=pid)
            result.append(RawJob(
                url=url,
                source_name=source.name,
                apply_url=apply_url,
                title=fields.get("title"),
                company=fields.get("company"),
                locations=fields.get("locations") or [],
                salary_lower=fields.get("salary_lower"),
                salary_upper=fields.get("salary_upper"),
                glassdoor_rating=fields.get("glassdoor_rating"),
                posted_at=fields.get("posted_at"),
                content=fields.get("content"),
            ))
        return result, all_problems
    finally:
        context.close()
        pw.stop()


# ---------------------------------------------------------------------------
# Job detail enrichment: LLM-driven browser extraction
# ---------------------------------------------------------------------------

def fetch_raw_job(job: RawJob, config: Any, config_path: Path) -> tuple[RawJob, list[str]]:
    """Visit job.url with the LLM agent and return (enriched RawJob, problems).

    Returns the job unchanged if content is already populated.
    The agent iteratively controls the browser (scroll, click, fill) to collect
    the complete job description and structured fields across multiple steps.
    """
    if job.content is not None:
        return job, []

    try:
        from jobagent.browser import browser_context, capture_page_state, execute_scan_action
        from jobagent.llm import ask_llm_to_extract_job, make_client
    except ModuleNotFoundError:
        return replace(job, content=job.content or ""), [
            "Detail extraction skipped because optional browser/LLM dependencies are not installed."
        ]

    client, model = make_client(config)
    pw, context = browser_context(config, config_path)
    try:
        page = context.new_page()
        page.goto(job.url, wait_until="domcontentloaded")
        # Single-entry dict keyed by job URL — mirrors the query_source_jobs structure
        accumulated: dict[str, dict] = {job.url: {}}
        all_problems: list[str] = []
        content_parts: list[str] = []
        history: list[Perception | Action] = []
        plan: dict | None = None

        for _ in range(_EXTRACT_MAX_ITERATIONS):
            page.wait_for_timeout(1500)
            aria, screenshot_b64 = capture_page_state(page)
            curr_url_base = _url_base(page.url)

            job_updates, next_action, selector, value, problems, plan, page_summary = ask_llm_to_extract_job(
                aria, screenshot_b64, page.url, client, model,
                history=history, job_data=accumulated, plan=plan,
            )
            all_problems.extend(problems)
            history.append(Perception(page_url=curr_url_base, summary=page_summary))

            new_fields: list[str] = []
            for job_dict in job_updates:
                fields = accumulated.setdefault(job_dict.get("url") or job.url, {})
                for field in ("title", "company", "apply_url", "salary_lower", "salary_upper",
                              "glassdoor_rating", "posted_at"):
                    if job_dict.get(field) and not fields.get(field):
                        fields[field] = job_dict[field]
                        new_fields.append(field)
                if job_dict.get("locations") and not fields.get("locations"):
                    fields["locations"] = job_dict["locations"]
                    new_fields.append("locations")
                # Accumulate content across scroll iterations
                if job_dict.get("content"):
                    content_parts.append(job_dict["content"])
                    new_fields.append("content")

            history.append(Action(
                next_action=next_action, selector=selector, value=value,
                description=f"Extracted fields: {new_fields}." if new_fields else "No new fields extracted.",
            ))

            if execute_scan_action(page, next_action, selector, value):
                break

        fields = accumulated.get(job.url) or next(iter(accumulated.values()), {})
        return replace(
            job,
            title=fields.get("title") or job.title,
            company=fields.get("company") or job.company,
            locations=fields.get("locations") or job.locations,
            apply_url=fields.get("apply_url") or job.apply_url,
            salary_lower=fields.get("salary_lower") or job.salary_lower,
            salary_upper=fields.get("salary_upper") or job.salary_upper,
            posted_at=fields.get("posted_at") or job.posted_at,
            content=" ".join(content_parts) or "",
            glassdoor_rating=fields.get("glassdoor_rating") or job.glassdoor_rating,
        ), all_problems
    except Exception:
        return replace(job, content=""), all_problems
    finally:
        context.close()
        pw.stop()


# ---------------------------------------------------------------------------
# File source
# ---------------------------------------------------------------------------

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
            source_name=str(entry.get("source") or source.name),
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
