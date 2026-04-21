from __future__ import annotations

import argparse
import base64
import datetime as dt
import html
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any


MICROSOFT_SEARCH_URL = "https://apply.careers.microsoft.com/api/pcsx/search"
MICROSOFT_JOB_PAGE = "https://jobs.careers.microsoft.com/global/en/job/{position_id}"
MICROSOFT_APPLY_URL = "https://apply.careers.microsoft.com/careers/apply?pid={position_id}"
USER_AGENT = "Mozilla/5.0 jobagent/0.1 (+local review-before-submit automation)"

LLM_DEFAULT_MODEL = "claude-sonnet-4-6"
LLM_MAX_ITERATIONS = 12

_FILL_TOOL: dict[str, Any] = {
    "name": "fill_form",
    "description": (
        "Submit the ordered list of UI actions to take on the current application page. "
        "Execute only safe, non-submitting actions. Use 'done' when all fillable fields "
        "are complete. Use 'needs_human' for fields requiring personal judgment."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "actions": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "action": {
                            "type": "string",
                            "enum": ["fill", "select", "click", "upload", "skip", "done", "needs_human"],
                        },
                        "selector": {"type": "string", "description": "CSS selector for the target element"},
                        "value": {"type": "string", "description": "Text value to fill or exact option label to select"},
                        "path": {"type": "string", "description": "File path for upload actions"},
                        "field": {"type": "string", "description": "Field name for skip actions"},
                        "reason": {"type": "string", "description": "Reason for skip or needs_human"},
                        "summary": {"type": "string", "description": "Summary of what was filled for done actions"},
                    },
                    "required": ["action"],
                },
            }
        },
        "required": ["actions"],
    },
}

_SYSTEM_PROMPT = (
    "You are filling a job application form on behalf of a candidate. "
    "You receive the page's ARIA accessibility snapshot and a screenshot of the current state.\n"
    "Use the fill_form tool to specify the exact UI actions to take.\n\n"
    "Rules:\n"
    "- NEVER click submit, apply, save, or any button that would send the application or advance past the current page.\n"
    "- Fill only fields that map clearly to the candidate profile. Skip anything uncertain.\n"
    "- For select/dropdown elements use the exact visible option text as the value.\n"
    "- For file inputs use the resume path from the candidate profile.\n"
    "- Return action 'done' when the visible fields are filled or you can make no further progress.\n"
    "- Return action 'needs_human' for fields requiring personal judgment: cover letters, salary expectations, open-ended essays, or anything sensitive.\n"
    "- Target interactive elements with precise CSS selectors (prefer id, then name attribute, then label-for association)."
)


class AgentError(RuntimeError):
    """Raised when the agent cannot safely continue."""


@dataclass(frozen=True)
class Job:
    source: str
    company: str
    title: str
    position_id: str
    display_id: str | None
    locations: list[str]
    url: str
    apply_url: str | None
    posted_at: str | None
    content: str
    salary_lower: int | None
    salary_upper: int | None
    glassdoor_rating: float | None
    ai_match: bool
    skill_matches: list[str]
    status: str
    reasons: list[str]
    score: int


@dataclass(frozen=True)
class SourceIssue:
    source: str
    message: str


def project_root() -> Path:
    return Path(__file__).resolve().parents[2]


def default_config_path() -> Path:
    return project_root() / "configs" / "job-agent.json"


def load_config(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def resolve_path(path_text: str, *, base: Path) -> Path:
    path = Path(path_text).expanduser()
    if path.is_absolute():
        return path
    return base / path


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


def clean_text(value: Any) -> str:
    if value is None:
        return ""
    text = html.unescape(str(value))
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"\\u[0-9a-fA-F]{4}", " ", text)
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def term_present(term: str, text: str) -> bool:
    return term.lower() in text.lower()


def parse_posted_ts(value: Any) -> str | None:
    if not value:
        return None
    try:
        return dt.datetime.fromtimestamp(int(value), tz=dt.UTC).date().isoformat()
    except (TypeError, ValueError, OSError):
        return None


def extract_salary_range(text: str) -> tuple[int | None, int | None]:
    """Extract likely annual base-salary range numbers from public job text."""
    normalized = html.unescape(text).replace("\\u0024", "$")
    salaryish_chunks: list[str] = []
    for keyword in ("base pay range", "base salary", "salary range", "USD", "$"):
        for match in re.finditer(re.escape(keyword), normalized, flags=re.IGNORECASE):
            start = max(0, match.start() - 300)
            end = min(len(normalized), match.end() + 600)
            salaryish_chunks.append(normalized[start:end])
    if not salaryish_chunks:
        return None, None

    numbers: list[int] = []
    for chunk in salaryish_chunks:
        for raw in re.findall(r"\$?\s*([1-4]\d{2})\s*,?\s*(\d{3})", chunk):
            numbers.append(int(raw[0] + raw[1]))
        for raw in re.findall(r"\$\s*([1-4]\d{2})\s*[kK]\b", chunk):
            numbers.append(int(raw) * 1000)
    plausible = [value for value in numbers if 100_000 <= value <= 500_000]
    if not plausible:
        return None, None
    return min(plausible), max(plausible)


def salary_range_text(job: Job) -> str:
    if job.salary_lower and job.salary_upper and job.salary_lower != job.salary_upper:
        return f"${job.salary_lower:,} - ${job.salary_upper:,}"
    if job.salary_upper:
        return f"up to ${job.salary_upper:,}"
    return "unknown"


def fetch_microsoft_page_content(position_id: str) -> str:
    url = MICROSOFT_JOB_PAGE.format(position_id=urllib.parse.quote(position_id))
    try:
        return clean_text(http_get_text(url, timeout=20))
    except Exception as exc:  # noqa: BLE001 - report page failures without killing the scan.
        return f"Unable to fetch public job page for enrichment: {exc}"


def source_issue_message(source: str, exc: Exception) -> str:
    text = str(exc)
    if "nodename nor servname provided" in text or "exit status 6" in text:
        return f"{source} search is unavailable because DNS/network access failed."
    if "timed out" in text or "exit status 28" in text:
        return f"{source} search timed out."
    return f"{source} search failed: {text}"


def microsoft_search(config: dict[str, Any]) -> list[dict[str, Any]]:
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


def evaluate_lead_file_job(raw: dict[str, Any], config: dict[str, Any]) -> Job:
    company = clean_text(raw.get("company") or "Unknown")
    content = clean_text(raw.get("content") or raw)
    raw_for_eval = {
        "id": raw.get("id") or re.sub(r"[^a-zA-Z0-9]+", "-", f"{company}-{raw.get('title', '')}").strip("-").lower(),
        "title": raw.get("title"),
        "locations": raw.get("locations") or ([raw["location"]] if raw.get("location") else []),
        "url": raw.get("url"),
        "apply_url": raw.get("apply_url"),
    }
    job = evaluate_job(source=clean_text(raw.get("source") or "lead_file"), company=company, raw=raw_for_eval, content=content, config=config)
    salary_lower = raw.get("salary_lower")
    salary_upper = raw.get("salary_upper")
    rating = raw.get("glassdoor_rating")
    if salary_lower is not None or salary_upper is not None or rating is not None:
        patched_raw = {**raw_for_eval}
        salary_text = ""
        if salary_lower is not None and salary_upper is not None:
            salary_text = f"salary ${salary_lower} - ${salary_upper}"
        elif salary_upper is not None:
            salary_text = f"salary ${salary_upper}"
        patched_content = " ".join([content, salary_text])
        patched_config = json.loads(json.dumps(config))
        if rating is not None:
            patched_config.setdefault("company_ratings", {})[company] = float(rating)
        job = evaluate_job(source=clean_text(raw.get("source") or "lead_file"), company=company, raw=patched_raw, content=patched_content, config=patched_config)
    return replace(job, url=raw.get("url") or job.url, apply_url=raw.get("apply_url") or job.apply_url)


def evaluate_job(
    *,
    source: str,
    company: str,
    raw: dict[str, Any],
    content: str,
    config: dict[str, Any],
) -> Job:
    criteria = config["criteria"]
    company_ratings = config.get("company_ratings", {})
    title = clean_text(raw.get("name") or raw.get("title"))
    position_id = str(raw.get("id") or raw.get("position_id") or "")
    display_id = raw.get("displayJobId") or raw.get("display_id")
    locations = [clean_text(item) for item in raw.get("standardizedLocations") or raw.get("locations") or []]
    if not locations and raw.get("location"):
        locations = [clean_text(raw["location"])]

    combined = " ".join([title, " ".join(locations), clean_text(content)])
    salary_lower, salary_upper = extract_salary_range(combined)
    rating = company_ratings.get(company)
    skill_matches = [term for term in criteria["required_skill_terms"] if term_present(term, combined)]
    ai_match = any(term_present(term, combined) for term in criteria["preferred_terms"])

    reasons: list[str] = []
    rejected = False
    needs_review = False

    if not any(term_present(term, combined) for term in criteria["required_title_or_content_terms"]):
        rejected = True
        reasons.append("Missing required software-engineer term")
    else:
        reasons.append("Matches software-engineer requirement")

    if not any(any(term.lower() in loc.lower() for term in criteria["near_locations"]) for loc in locations):
        rejected = True
        reasons.append("Location is not in the approved Shoreline-area set")
    else:
        reasons.append("Location is in the approved Shoreline-area set")

    salary_min = int(criteria["base_salary_upper_bound_minimum"])
    if salary_upper is None:
        needs_review = True
        reasons.append("Could not verify salary upper bound from public text")
    elif salary_upper <= salary_min:
        rejected = True
        reasons.append(f"Salary upper bound ${salary_upper:,} is not above ${salary_min:,}")
    else:
        reasons.append(f"Salary upper bound ${salary_upper:,} is above ${salary_min:,}")

    if not skill_matches:
        rejected = True
        reasons.append("No configured skill terms matched the job text")
    else:
        reasons.append(f"Skill matches: {', '.join(skill_matches[:8])}")

    if ai_match:
        reasons.append("AI-related terms found")
    else:
        reasons.append("No AI-related preferred terms found")

    if rating is None:
        needs_review = True
        reasons.append("No configured Glassdoor rating for company")
    elif rating >= float(criteria["preferred_glassdoor_rating_minimum"]):
        reasons.append(f"Configured Glassdoor rating {rating:.1f} meets preference")
    else:
        reasons.append(f"Configured Glassdoor rating {rating:.1f} is below preference")

    score = len(skill_matches) * 10 + (25 if ai_match else 0) + (10 if rating and rating >= 4 else 0)
    if rejected:
        status = "rejected"
    elif needs_review:
        status = "needs_review"
    else:
        status = "qualified"

    return Job(
        source=source,
        company=company,
        title=title,
        position_id=position_id,
        display_id=str(display_id) if display_id else None,
        locations=locations,
        url=MICROSOFT_JOB_PAGE.format(position_id=position_id) if source == "microsoft" else str(raw.get("url", "")),
        apply_url=MICROSOFT_APPLY_URL.format(position_id=position_id) if source == "microsoft" else raw.get("apply_url"),
        posted_at=parse_posted_ts(raw.get("postedTs")),
        content=clean_text(content),
        salary_lower=salary_lower,
        salary_upper=salary_upper,
        glassdoor_rating=rating,
        ai_match=ai_match,
        skill_matches=skill_matches,
        status=status,
        reasons=reasons,
        score=score,
    )


def scan_jobs(config: dict[str, Any], config_path: Path) -> tuple[list[Job], list[SourceIssue]]:
    jobs: list[Job] = []
    issues: list[SourceIssue] = []
    if config.get("sources", {}).get("microsoft", {}).get("enabled", False):
        try:
            microsoft_jobs = microsoft_search(config)
        except AgentError as exc:
            issues.append(SourceIssue(source="microsoft", message=source_issue_message("Microsoft Careers", exc)))
            microsoft_jobs = []
        for raw in microsoft_jobs:
            try:
                position_id = str(raw.get("id"))
                content = " ".join([
                    clean_text(raw),
                    fetch_microsoft_page_content(position_id),
                ])
                jobs.append(evaluate_job(source="microsoft", company="Microsoft", raw=raw, content=content, config=config))
            except Exception as exc:  # noqa: BLE001 - keep one malformed job from killing the daily report.
                position_id = str(raw.get("id") or "unknown")
                issues.append(SourceIssue(source="microsoft", message=f"Skipped job {position_id}: {exc}"))
    for raw in lead_file_jobs(config, config_path):
        try:
            jobs.append(evaluate_lead_file_job(raw, config))
        except Exception as exc:  # noqa: BLE001 - keep a bad manual lead from killing the daily report.
            issue_id = raw.get("id") or raw.get("title") or "unknown"
            issues.append(SourceIssue(source="lead_file", message=f"Skipped lead {issue_id}: {exc}"))
    return sorted(jobs, key=lambda job: (job.status != "qualified", -job.score, job.title)), issues


def job_to_dict(job: Job) -> dict[str, Any]:
    return {
        "source": job.source,
        "company": job.company,
        "title": job.title,
        "position_id": job.position_id,
        "display_id": job.display_id,
        "locations": job.locations,
        "url": job.url,
        "apply_url": job.apply_url,
        "posted_at": job.posted_at,
        "salary_lower": job.salary_lower,
        "salary_upper": job.salary_upper,
        "glassdoor_rating": job.glassdoor_rating,
        "ai_match": job.ai_match,
        "skill_matches": job.skill_matches,
        "status": job.status,
        "reasons": job.reasons,
        "score": job.score,
    }


def markdown_anchor(text: str) -> str:
    anchor = text.strip().lower()
    anchor = re.sub(r"[^\w\s-]", "", anchor)
    anchor = re.sub(r"\s+", "-", anchor)
    return anchor.strip("-")


def markdown_escape_cell(text: Any) -> str:
    return str(text).replace("|", "\\|").replace("\n", " ")


def write_reports(jobs: list[Job], issues: list[SourceIssue], config: dict[str, Any], config_path: Path) -> tuple[Path, Path]:
    root = config_path.resolve().parents[1]
    state_dir = resolve_path(config["output"]["state_dir"], base=root)
    report_dir = state_dir / "reports"
    review_dir = state_dir / "review-packets"
    report_dir.mkdir(parents=True, exist_ok=True)
    review_dir.mkdir(parents=True, exist_ok=True)

    stamp = dt.datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    json_path = report_dir / f"job-scan-{stamp}.json"
    md_path = report_dir / f"job-scan-{stamp}.md"

    payload = {
        "generated_at": dt.datetime.now(dt.UTC).isoformat(),
        "review_before_submit": bool(config["output"].get("review_before_submit", True)),
        "source_issues": [issue.__dict__ for issue in issues],
        "jobs": [job_to_dict(job) for job in jobs],
    }
    json_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    qualified = [job for job in jobs if job.status == "qualified"]
    needs_review = [job for job in jobs if job.status == "needs_review"]
    rejected = [job for job in jobs if job.status == "rejected"]
    anchor_counts: dict[str, int] = {}
    job_anchors: dict[tuple[str, str, str], str] = {}
    for job in jobs:
        base_anchor = markdown_anchor(job.title or job.position_id or "job")
        count = anchor_counts.get(base_anchor, 0)
        anchor_counts[base_anchor] = count + 1
        anchor = base_anchor if count == 0 else f"{base_anchor}-{count}"
        job_anchors[(job.source, job.position_id, job.title)] = anchor

    lines = [
        "# Job Scan Report",
        "",
        f"Generated: {payload['generated_at']}",
        f"Review before submit: {payload['review_before_submit']}",
        "",
        f"Qualified: {len(qualified)}",
        f"Needs review: {len(needs_review)}",
        f"Rejected: {len(rejected)}",
        "",
        "## Summary",
        "",
        "| Company name | Job title | Location | Status | Score | Salary range | AI match |",
        "| --- | --- | --- | --- | ---: | --- | --- |",
    ]
    if jobs:
        for job in jobs:
            anchor = job_anchors[(job.source, job.position_id, job.title)]
            salary = salary_range_text(job)
            lines.append(
                "| "
                f"{markdown_escape_cell(job.company)} | "
                f"[{markdown_escape_cell(job.title)}](#{anchor}) | "
                f"{markdown_escape_cell(', '.join(job.locations) or 'unknown')} | "
                f"{job.status} | "
                f"{job.score} | "
                f"{salary} | "
                f"{'yes' if job.ai_match else 'no'} |"
            )
    else:
        lines.append("| None | None |  |  |  |  |  |")
    lines.append("")
    if issues:
        lines.extend(["## Source Issues", ""])
        for issue in issues:
            lines.append(f"- {issue.source}: {issue.message}")
        lines.append("")
    for section, items in (("Qualified", qualified), ("Needs Review", needs_review), ("Rejected", rejected[:20])):
        lines.extend([f"## {section}", ""])
        if not items:
            lines.extend(["None.", ""])
            continue
        for job in items:
            salary = f"${job.salary_upper:,}" if job.salary_upper else "unknown"
            anchor = job_anchors[(job.source, job.position_id, job.title)]
            lines.extend([
                f'### <a id="{anchor}"></a>{job.title}',
                f"- Company: {job.company}",
                f"- Location: {', '.join(job.locations) or 'unknown'}",
                f"- Salary upper bound: {salary}",
                f"- AI match: {'yes' if job.ai_match else 'no'}",
                f"- Score: {job.score}",
                f"- Job URL: {job.url}",
                f"- Apply URL: {job.apply_url or 'unknown'}",
                "- Reasons:",
            ])
            lines.extend([f"  - {reason}" for reason in job.reasons])
            lines.append("")
            if job.status == "qualified":
                packet_path = review_dir / f"{job.company.lower()}-{job.position_id}.json"
                packet = {
                    "job": job_to_dict(job),
                    "profile": config["profile"],
                    "instruction": "Review this packet before submitting. The agent must not submit automatically.",
                }
                packet_path.write_text(json.dumps(packet, indent=2), encoding="utf-8")
                lines.append(f"- Review packet: {packet_path}")
                lines.append("")
    md_path.write_text("\n".join(lines), encoding="utf-8")
    return md_path, json_path


def require_anthropic() -> Any:
    try:
        import anthropic as _anthropic
        return _anthropic
    except ModuleNotFoundError as exc:
        raise AgentError(
            "Anthropic SDK is not installed. Run: pip install -e '.[llm]'"
        ) from exc


def capture_page_state(page: Any) -> tuple[str, str]:
    """Returns (aria_snapshot_text, screenshot_base64_jpeg)."""
    try:
        aria = page.locator("body").aria_snapshot()
    except Exception:
        try:
            snap = page.accessibility.snapshot()
            aria = json.dumps(snap, indent=2)
        except Exception:
            aria = "(accessibility snapshot unavailable)"
    screenshot_bytes = page.screenshot(type="jpeg", quality=60, full_page=False)
    return aria, base64.standard_b64encode(screenshot_bytes).decode()


def ask_llm_for_actions(
    aria: str,
    screenshot_b64: str,
    profile: dict[str, Any],
    error_context: str,
    client: Any,
    model: str,
) -> list[dict[str, Any]]:
    user_parts: list[Any] = []
    if error_context:
        user_parts.append({
            "type": "text",
            "text": f"Errors from previous actions (adjust selectors accordingly):\n{error_context}\n",
        })
    user_parts.extend([
        {
            "type": "text",
            "text": (
                f"Candidate profile:\n{json.dumps(profile, indent=2)}\n\n"
                f"ARIA accessibility snapshot:\n{aria}"
            ),
        },
        {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": screenshot_b64}},
        {"type": "text", "text": "Fill the visible form fields using the fill_form tool."},
    ])
    response = client.messages.create(
        model=model,
        max_tokens=2048,
        system=[{"type": "text", "text": _SYSTEM_PROMPT, "cache_control": {"type": "ephemeral"}}],
        tools=[_FILL_TOOL],
        tool_choice={"type": "tool", "name": "fill_form"},
        messages=[{"role": "user", "content": user_parts}],
    )
    for block in response.content:
        if block.type == "tool_use" and block.name == "fill_form":
            return block.input.get("actions", [])
    return [{"action": "done", "summary": "No tool call in response"}]


def execute_actions(
    page: Any,
    actions: list[dict[str, Any]],
    config: dict[str, Any],
) -> tuple[list[str], list[str], bool, str]:
    """Returns (filled, skipped, should_stop, stop_or_error_msg)."""
    _, PlaywrightTimeoutError = require_playwright()
    filled: list[str] = []
    skipped: list[str] = []
    errors: list[str] = []

    for act in actions:
        kind = act.get("action")
        if kind in ("done", "needs_human"):
            reason = act.get("reason") or act.get("summary") or ""
            return filled, skipped, True, f"{kind}: {reason}"
        if kind == "skip":
            skipped.append(f"{act.get('field', '?')}: {act.get('reason', '')}")
            continue
        selector = act.get("selector", "")
        value = act.get("value", "")
        try:
            if kind == "fill":
                page.locator(selector).first.fill(value, timeout=2000)
                filled.append(f"{selector}={value[:40]}")
            elif kind == "select":
                page.locator(selector).first.select_option(label=value, timeout=2000)
                filled.append(f"{selector}={value}")
            elif kind == "click":
                page.locator(selector).first.click(timeout=2000)
                filled.append(f"click:{selector}")
            elif kind == "upload":
                path = act.get("path") or config["profile"].get("resume_path", "")
                if path and Path(path).exists():
                    page.locator(selector).first.set_input_files(path, timeout=2000)
                    filled.append(f"upload:{selector}")
        except PlaywrightTimeoutError:
            errors.append(f"Timeout: {kind} {selector!r}")
        except Exception as exc:
            errors.append(f"Error on {kind} {selector!r}: {exc}")

    return filled, skipped, False, "\n".join(errors)


def llm_fill_loop(page: Any, config: dict[str, Any]) -> list[str]:
    anthropic_mod = require_anthropic()
    api_key = os.environ.get("ANTHROPIC_API_KEY") or config.get("llm", {}).get("api_key", "")
    if not api_key:
        raise AgentError("Set ANTHROPIC_API_KEY env var or config.llm.api_key for LLM form filling.")
    model = config.get("llm", {}).get("model", LLM_DEFAULT_MODEL)
    client = anthropic_mod.Anthropic(api_key=api_key)
    profile = config["profile"]
    all_filled: list[str] = []
    error_context = ""

    for _ in range(LLM_MAX_ITERATIONS):
        page.wait_for_timeout(800)
        aria, screenshot_b64 = capture_page_state(page)
        actions = ask_llm_for_actions(aria, screenshot_b64, profile, error_context, client, model)
        filled, skipped, stop, msg = execute_actions(page, actions, config)
        all_filled.extend(filled)
        if stop:
            label = "paused — human input needed" if msg.startswith("needs_human") else "done"
            print(f"LLM filler {label}: {msg}")
            break
        error_context = msg
        if not filled and not skipped:
            break

    return all_filled


def require_playwright() -> Any:
    try:
        from playwright.sync_api import TimeoutError as PlaywrightTimeoutError  # type: ignore
        from playwright.sync_api import sync_playwright  # type: ignore
    except ModuleNotFoundError as exc:
        raise AgentError(
            "Playwright is not installed. Run: python3 -m pip install -e '.[browser]' "
            "&& python3 -m playwright install chromium"
        ) from exc
    return sync_playwright, PlaywrightTimeoutError


_STEALTH_ARGS = [
    "--disable-blink-features=AutomationControlled",
    "--no-first-run",
    "--no-default-browser-check",
]
_STEALTH_SCRIPT = "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"


def browser_context(config: dict[str, Any], config_path: Path):
    sync_playwright, _ = require_playwright()
    root = config_path.resolve().parents[1]
    profile_dir = resolve_path(config["browser"]["profile_dir"], base=root)
    profile_dir.mkdir(parents=True, exist_ok=True)
    pw = sync_playwright().start()
    try:
        launch_kwargs: dict[str, Any] = {
            "headless": bool(config["browser"].get("headless", False)),
            "args": _STEALTH_ARGS,
            "ignore_default_args": ["--enable-automation"],
        }
        try:
            context = pw.chromium.launch_persistent_context(
                str(profile_dir),
                channel="chrome",
                **launch_kwargs,
            )
        except Exception:
            context = pw.chromium.launch_persistent_context(
                str(profile_dir),
                **launch_kwargs,
            )
        context.add_init_script(_STEALTH_SCRIPT)
        return pw, context
    except Exception:
        pw.stop()
        raise


def command_login(args: argparse.Namespace) -> int:
    config_path = Path(args.config)
    config = load_config(config_path)
    pw, context = browser_context(config, config_path)
    page = context.pages[0] if context.pages else context.new_page()
    page.goto("https://apply.careers.microsoft.com/careers/profile", wait_until="domcontentloaded")
    print("Browser opened with the persistent JobAgent profile.")
    print("Log in using your Google-backed Microsoft Careers account, then return here and press Enter.")
    input()
    context.close()
    pw.stop()
    print("Saved browser session for future runs.")
    return 0


def command_apply(args: argparse.Namespace) -> int:
    config_path = Path(args.config)
    config = load_config(config_path)
    if not config["output"].get("review_before_submit", True):
        raise AgentError("Refusing to apply because review_before_submit is not enabled.")

    apply_url = args.apply_url
    if args.position_id:
        apply_url = MICROSOFT_APPLY_URL.format(position_id=args.position_id)
    if not apply_url:
        raise AgentError("Provide --position-id or --apply-url.")

    pw, context = browser_context(config, config_path)
    try:
        page = context.pages[0] if context.pages else context.new_page()
        page.goto(apply_url, wait_until="domcontentloaded")
        page.wait_for_timeout(3000)
        filled = llm_fill_loop(page, config)
        print(f"Opened application: {apply_url}")
        print(f"LLM-filled fields: {', '.join(filled) if filled else 'none'}")
        print("Review the application in the browser. This command will not submit it.")
        print("Press Enter here when you are done reviewing or want to close the browser context.")
        input()
    finally:
        context.close()
        pw.stop()
    return 0


def command_scan(args: argparse.Namespace) -> int:
    config_path = Path(args.config)
    config = load_config(config_path)
    jobs, issues = scan_jobs(config, config_path)
    md_path, json_path = write_reports(jobs, issues, config, config_path)
    print(f"Scanned {len(jobs)} jobs.")
    print(f"Report: {md_path}")
    print(f"JSON: {json_path}")
    if issues:
        print("Source issues:")
        for issue in issues:
            print(f"- {issue.source}: {issue.message}")
    qualified = [job for job in jobs if job.status == "qualified"]
    if qualified:
        print("Qualified jobs:")
        for job in qualified[:10]:
            salary = f"${job.salary_upper:,}" if job.salary_upper else "unknown salary"
            print(f"- {job.title} | {', '.join(job.locations)} | {salary} | {job.apply_url}")
    else:
        print("No fully qualified jobs found. Check the report for roles needing salary/company review.")
    return 0


def command_daily(args: argparse.Namespace) -> int:
    return command_scan(args)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Review-before-submit job search and application agent")
    parser.add_argument("--config", default=str(default_config_path()), help="Path to job-agent JSON config")
    subparsers = parser.add_subparsers(dest="command", required=True)

    subparsers.add_parser("login", help="Open a persistent browser profile for one-time login")
    subparsers.add_parser("scan", help="Scan configured job sources and write reports")
    subparsers.add_parser("daily", help="Run the daily scan workflow")

    apply_parser = subparsers.add_parser("apply", help="Open and safely prefill an application for review")
    apply_parser.add_argument("--position-id", help="Microsoft position id")
    apply_parser.add_argument("--apply-url", help="Direct application URL")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "login":
            return command_login(args)
        if args.command == "scan":
            return command_scan(args)
        if args.command == "daily":
            return command_daily(args)
        if args.command == "apply":
            return command_apply(args)
        raise AgentError(f"Unknown command: {args.command}")
    except AgentError as exc:
        print(f"jobagent: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("Interrupted.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
