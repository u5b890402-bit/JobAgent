from __future__ import annotations

import datetime as dt
import html
import json
import re
from dataclasses import replace
from pathlib import Path
from typing import Any

from jobagent.config import resolve_path
from jobagent.models import Job, SourceIssue
from jobagent.constants import MICROSOFT_APPLY_URL, MICROSOFT_JOB_PAGE


# ---------------------------------------------------------------------------
# Text utilities
# ---------------------------------------------------------------------------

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
    plausible = [v for v in numbers if 100_000 <= v <= 500_000]
    if not plausible:
        return None, None
    return min(plausible), max(plausible)


def salary_range_text(job: Job) -> str:
    if job.salary_lower and job.salary_upper and job.salary_lower != job.salary_upper:
        return f"${job.salary_lower:,} - ${job.salary_upper:,}"
    if job.salary_upper:
        return f"up to ${job.salary_upper:,}"
    return "unknown"


# ---------------------------------------------------------------------------
# Evaluation
# ---------------------------------------------------------------------------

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

    reasons.append("AI-related terms found" if ai_match else "No AI-related preferred terms found")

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
    job = evaluate_job(
        source=clean_text(raw.get("source") or "lead_file"),
        company=company,
        raw=raw_for_eval,
        content=content,
        config=config,
    )
    salary_lower = raw.get("salary_lower")
    salary_upper = raw.get("salary_upper")
    rating = raw.get("glassdoor_rating")
    if salary_lower is not None or salary_upper is not None or rating is not None:
        salary_text = ""
        if salary_lower is not None and salary_upper is not None:
            salary_text = f"salary ${salary_lower} - ${salary_upper}"
        elif salary_upper is not None:
            salary_text = f"salary ${salary_upper}"
        patched_config = json.loads(json.dumps(config))
        if rating is not None:
            patched_config.setdefault("company_ratings", {})[company] = float(rating)
        job = evaluate_job(
            source=clean_text(raw.get("source") or "lead_file"),
            company=company,
            raw=raw_for_eval,
            content=" ".join([content, salary_text]),
            config=patched_config,
        )
    return replace(job, url=raw.get("url") or job.url, apply_url=raw.get("apply_url") or job.apply_url)


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------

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


def _markdown_anchor(text: str) -> str:
    anchor = text.strip().lower()
    anchor = re.sub(r"[^\w\s-]", "", anchor)
    anchor = re.sub(r"\s+", "-", anchor)
    return anchor.strip("-")


def _markdown_escape_cell(text: Any) -> str:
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
        base_anchor = _markdown_anchor(job.title or job.position_id or "job")
        count = anchor_counts.get(base_anchor, 0)
        anchor_counts[base_anchor] = count + 1
        anchor = base_anchor if count == 0 else f"{base_anchor}-{count}"
        job_anchors[(job.source, job.position_id, job.title)] = anchor

    lines = [
        "# Job Scan Report", "",
        f"Generated: {payload['generated_at']}",
        f"Review before submit: {payload['review_before_submit']}", "",
        f"Qualified: {len(qualified)}",
        f"Needs review: {len(needs_review)}",
        f"Rejected: {len(rejected)}", "",
        "## Summary", "",
        "| Company name | Job title | Location | Status | Score | Salary range | AI match |",
        "| --- | --- | --- | --- | ---: | --- | --- |",
    ]
    if jobs:
        for job in jobs:
            anchor = job_anchors[(job.source, job.position_id, job.title)]
            lines.append(
                "| "
                f"{_markdown_escape_cell(job.company)} | "
                f"[{_markdown_escape_cell(job.title)}](#{anchor}) | "
                f"{_markdown_escape_cell(', '.join(job.locations) or 'unknown')} | "
                f"{job.status} | {job.score} | "
                f"{salary_range_text(job)} | "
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
