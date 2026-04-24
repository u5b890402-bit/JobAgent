from __future__ import annotations

import datetime as dt
import html
import json
import logging
import re
import urllib.parse
from pathlib import Path
from typing import Any

from jobagent.config import resolve_path
from jobagent.models import Config, EvaluationResult, RawJob, SourceIssue

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Glassdoor real-time rating fetch
# ---------------------------------------------------------------------------

_glassdoor_cache: dict[str, float | None] = {}


# CSS module suffixes (e.g. "__kSwU7") change between deploys; match on stable prefixes only.
_GD_CONTAINER_RE = re.compile(r'class="employer-card_employerNameContainer[^"]*"')
_GD_NAME_RE = re.compile(r'class="employer-card_employerName[^"]*"[^>]*>([^<]+)<')
_GD_RATING_RE = re.compile(r'class="employer-card_employerRatingContainer[^"]*"[^>]*>([0-9]+(?:\.[0-9]+)?)')


def _try_glassdoor_http(company: str) -> float | None:
    try:
        from jobagent.scanning import http_get_text
        q = urllib.parse.quote_plus(company)
        page = http_get_text(
            f"https://www.glassdoor.com/Search/results.htm?keyword={q}&locT=N",
            timeout=10,
        )
        company_lower = company.lower()
        for container_m in _GD_CONTAINER_RE.finditer(page):
            # Scan a 500-char window starting at each container — enough to hold both spans.
            chunk = page[container_m.start(): container_m.start() + 500]
            name_m = _GD_NAME_RE.search(chunk)
            rating_m = _GD_RATING_RE.search(chunk)
            if not (name_m and rating_m):
                continue
            found = name_m.group(1).strip().lower()
            if company_lower in found or found in company_lower:
                v = float(rating_m.group(1))
                if 1.0 <= v <= 5.0:
                    return v
    except Exception as exc:
        log.debug("Glassdoor HTTP fetch failed for %r: %s", company, exc)
    return None


def fetch_glassdoor_rating(company: str) -> float | None:
    """Return the current Glassdoor rating for company, cached per process."""
    if company not in _glassdoor_cache:
        _glassdoor_cache[company] = _try_glassdoor_http(company)
    return _glassdoor_cache[company]


# ---------------------------------------------------------------------------
# LLM fallback evaluation
# ---------------------------------------------------------------------------

_LLM_EVAL_TOOL: dict[str, Any] = {
    "name": "evaluate_job",
    "description": "Evaluate a job posting against the provided criteria.",
    "input_schema": {
        "type": "object",
        "properties": {
            "is_software_engineering_role": {
                "type": "boolean",
                "description": (
                    "True if this is a software engineering, SWE, SDE, or equivalent "
                    "technical individual-contributor role."
                ),
            },
            "matched_skill_terms": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "Skill terms from the provided list that are present or clearly "
                    "implied by the job description."
                ),
            },
            "salary_lower": {
                "type": "integer",
                "description": "Annual base salary lower bound in USD. Omit if not stated.",
            },
            "salary_upper": {
                "type": "integer",
                "description": "Annual base salary upper bound in USD. Omit if not stated.",
            },
        },
        "required": ["is_software_engineering_role", "matched_skill_terms"],
    },
}


def _llm_evaluate_fields(
    title: str,
    content: str,
    skill_terms: list[str],
    config: Config,
) -> dict[str, Any]:
    """Call the LLM to evaluate fields that rigid matching failed to resolve.

    Returns a dict with keys: is_software_engineering_role (bool),
    matched_skill_terms (list[str]), salary_lower (int|None), salary_upper (int|None).
    Returns {} on any error.
    """
    try:
        from jobagent.llm import make_client
        client, model = make_client(config)
        text = (
            f"Job title: {title}\n\n"
            f"Job description:\n{content[:4000]}\n\n"
            f"Skill terms to check: {', '.join(skill_terms)}"
        )
        response = client.messages.create(
            model=model,
            max_tokens=1024,
            system="Evaluate the job posting. Base your answers only on what is stated in the posting.",
            tools=[_LLM_EVAL_TOOL],
            tool_choice={"type": "tool", "name": "evaluate_job"},
            messages=[{"role": "user", "content": text}],
        )
        for block in response.content:
            if block.type == "tool_use" and block.name == "evaluate_job":
                return block.input
    except Exception as exc:
        log.warning("LLM evaluation fallback failed: %s", exc)
    return {}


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


def salary_range_text(salary_lower: int | None, salary_upper: int | None) -> str:
    if salary_lower and salary_upper and salary_lower != salary_upper:
        return f"${salary_lower:,} - ${salary_upper:,}"
    if salary_upper:
        return f"up to ${salary_upper:,}"
    return "unknown"


# ---------------------------------------------------------------------------
# Evaluation
# ---------------------------------------------------------------------------

def evaluate_job(raw: RawJob, config: Config) -> EvaluationResult:
    criteria = config.criteria
    title = clean_text(raw.title)
    locations = [clean_text(loc) for loc in raw.locations]
    content = clean_text(raw.content)
    combined = " ".join([title, " ".join(locations), content])

    # Salary: prefer pre-populated values, fall back to regex extraction
    salary_lower = raw.salary_lower
    salary_upper = raw.salary_upper
    if salary_lower is None and salary_upper is None:
        salary_lower, salary_upper = extract_salary_range(combined)

    # Glassdoor rating: prefer pre-populated, then real-time fetch, then config lookup
    rating = raw.glassdoor_rating
    if rating is None and raw.company:
        rating = fetch_glassdoor_rating(raw.company)
        if rating is None:
            rating = config.company_ratings.get(raw.company)

    # Rigid matching
    title_match = any(term_present(term, combined) for term in criteria["required_title_or_content_terms"])
    skill_matches = [term for term in criteria["required_skill_terms"] if term_present(term, combined)]
    ai_match = any(term_present(term, combined) for term in criteria["preferred_terms"])

    # LLM fallback when any rigid check produced no result
    llm_used = False
    if not title_match or not skill_matches or (salary_lower is None and salary_upper is None):
        llm_result = _llm_evaluate_fields(title, content, criteria["required_skill_terms"], config)
        if llm_result:
            llm_used = True
            if not title_match:
                title_match = bool(llm_result.get("is_software_engineering_role", False))
            if not skill_matches:
                skill_matches = [
                    t for t in (llm_result.get("matched_skill_terms") or [])
                    if t in criteria["required_skill_terms"]
                ]
            if salary_lower is None and salary_upper is None:
                salary_lower = llm_result.get("salary_lower")
                salary_upper = llm_result.get("salary_upper")

    reasons: list[str] = []
    rejected = False
    needs_review = False
    llm_tag = " (LLM)" if llm_used else ""

    if not title_match:
        rejected = True
        reasons.append("Missing required software-engineer term")
    else:
        reasons.append(f"Matches software-engineer requirement{llm_tag}")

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
        reasons.append(f"Salary upper bound ${salary_upper:,} is above ${salary_min:,}{llm_tag}")

    if not skill_matches:
        rejected = True
        reasons.append("No configured skill terms matched the job text")
    else:
        reasons.append(f"Skill matches: {', '.join(skill_matches[:8])}{llm_tag}")

    reasons.append("AI-related terms found" if ai_match else "No AI-related preferred terms found")

    if rating is None:
        needs_review = True
        reasons.append("No Glassdoor rating available for company")
    elif rating >= float(criteria["preferred_glassdoor_rating_minimum"]):
        reasons.append(f"Glassdoor rating {rating:.1f} meets preference")
    else:
        reasons.append(f"Glassdoor rating {rating:.1f} is below preference")

    score = len(skill_matches) * 10 + (25 if ai_match else 0) + (10 if rating and rating >= 4 else 0)
    if rejected:
        status = "rejected"
    elif needs_review:
        status = "needs_review"
    else:
        status = "qualified"

    return EvaluationResult(
        job=raw,
        status=status,
        score=score,
        reasons=reasons,
        skill_matches=skill_matches,
        ai_match=ai_match,
        salary_lower=salary_lower,
        salary_upper=salary_upper,
    )


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------

def result_to_dict(result: EvaluationResult) -> dict[str, Any]:
    job = result.job
    return {
        "source": job.source_name,
        "company": job.company,
        "title": job.title,
        "position_id": job.extra.get("position_id"),
        "display_id": job.extra.get("display_id"),
        "locations": job.locations,
        "url": job.url,
        "apply_url": job.apply_url,
        "posted_at": job.posted_at,
        "salary_lower": result.salary_lower,
        "salary_upper": result.salary_upper,
        "glassdoor_rating": job.glassdoor_rating,
        "ai_match": result.ai_match,
        "skill_matches": result.skill_matches,
        "status": result.status,
        "reasons": result.reasons,
        "score": result.score,
    }


def _markdown_anchor(text: str) -> str:
    anchor = text.strip().lower()
    anchor = re.sub(r"[^\w\s-]", "", anchor)
    anchor = re.sub(r"\s+", "-", anchor)
    return anchor.strip("-")


def _markdown_escape_cell(text: Any) -> str:
    return str(text).replace("|", "\\|").replace("\n", " ")


def write_reports(
    results: list[EvaluationResult],
    issues: list[SourceIssue],
    config: Config,
    config_path: Path,
) -> tuple[Path, Path]:
    root = config_path.resolve().parents[1]
    state_dir = resolve_path(config.output["state_dir"], base=root)
    report_dir = state_dir / "reports"
    review_dir = state_dir / "review-packets"
    report_dir.mkdir(parents=True, exist_ok=True)
    review_dir.mkdir(parents=True, exist_ok=True)

    stamp = dt.datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    json_path = report_dir / f"job-scan-{stamp}.json"
    md_path = report_dir / f"job-scan-{stamp}.md"

    payload = {
        "generated_at": dt.datetime.now(dt.UTC).isoformat(),
        "review_before_submit": bool(config.output.get("review_before_submit", True)),
        "source_issues": [issue.__dict__ for issue in issues],
        "jobs": [result_to_dict(r) for r in results],
    }
    json_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    qualified = [r for r in results if r.status == "qualified"]
    needs_review = [r for r in results if r.status == "needs_review"]
    rejected = [r for r in results if r.status == "rejected"]

    anchor_counts: dict[str, int] = {}
    result_anchors: dict[int, str] = {}
    for idx, result in enumerate(results):
        base_anchor = _markdown_anchor(result.job.title or result.job.extra.get("position_id") or "job")
        count = anchor_counts.get(base_anchor, 0)
        anchor_counts[base_anchor] = count + 1
        result_anchors[idx] = base_anchor if count == 0 else f"{base_anchor}-{count}"

    result_index = {id(r): i for i, r in enumerate(results)}

    lines = [
        "# Job Scan Report", "",
        f"Generated: {payload['generated_at']}",
        f"Review before submit: {payload['review_before_submit']}", "",
        f"Qualified: {len(qualified)}",
        f"Needs review: {len(needs_review)}",
        f"Rejected: {len(rejected)}", "",
        "## Summary", "",
        "| Company | Job title | Location | Status | Score | Salary range | AI match |",
        "| --- | --- | --- | --- | ---: | --- | --- |",
    ]
    for result in results:
        anchor = result_anchors[result_index[id(result)]]
        lines.append(
            "| "
            f"{_markdown_escape_cell(result.job.company)} | "
            f"[{_markdown_escape_cell(result.job.title)}](#{anchor}) | "
            f"{_markdown_escape_cell(', '.join(result.job.locations) or 'unknown')} | "
            f"{result.status} | {result.score} | "
            f"{salary_range_text(result.salary_lower, result.salary_upper)} | "
            f"{'yes' if result.ai_match else 'no'} |"
        )
    if not results:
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
        for result in items:
            anchor = result_anchors[result_index[id(result)]]
            salary = f"${result.salary_upper:,}" if result.salary_upper else "unknown"
            lines.extend([
                f'### <a id="{anchor}"></a>{result.job.title}',
                f"- Company: {result.job.company}",
                f"- Location: {', '.join(result.job.locations) or 'unknown'}",
                f"- Salary upper bound: {salary}",
                f"- AI match: {'yes' if result.ai_match else 'no'}",
                f"- Score: {result.score}",
                f"- Job URL: {result.job.url}",
                f"- Apply URL: {result.job.apply_url or 'unknown'}",
                "- Reasons:",
            ])
            lines.extend([f"  - {reason}" for reason in result.reasons])
            lines.append("")
            if result.status == "qualified":
                pid = result.job.extra.get("position_id", "unknown")
                company_slug = (result.job.company or "unknown").lower()
                packet_path = review_dir / f"{company_slug}-{pid}.json"
                packet = {
                    "job": result_to_dict(result),
                    "profile": config.profile,
                    "instruction": "Review this packet before submitting. The agent must not submit automatically.",
                }
                packet_path.write_text(json.dumps(packet, indent=2), encoding="utf-8")
                lines.append(f"- Review packet: {packet_path}")
                lines.append("")

    md_path.write_text("\n".join(lines), encoding="utf-8")
    return md_path, json_path
