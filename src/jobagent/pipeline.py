from __future__ import annotations

from pathlib import Path

from jobagent.evaluation import evaluate_job
from jobagent.models import AgentError, Config, EvaluationResult, RawJob, Source, SourceIssue
from jobagent.scanning import fetch_raw_job, lead_file_jobs, query_source_jobs, source_issue_message


def _fetch_source(source: Source, config: Config, config_path: Path) -> tuple[list[RawJob], list[str]]:
    if source.kind == "file":
        return lead_file_jobs(source, config_path), []
    if source.kind == "query":
        return query_source_jobs(source, config, config_path)
    raise AgentError(f"Unknown source kind: {source.kind!r}")


def scan_jobs(config: Config, config_path: Path) -> tuple[list[EvaluationResult], list[SourceIssue]]:
    """Fetch from all enabled sources, enrich each job, and evaluate against criteria."""
    results: list[EvaluationResult] = []
    issues: list[SourceIssue] = []

    for source in config.sources:
        if not source.enabled:
            continue
        try:
            raw_jobs, scan_problems = _fetch_source(source, config, config_path)
        except AgentError as exc:
            issues.append(SourceIssue(source=source.name, message=source_issue_message(source.name, exc)))
            raw_jobs, scan_problems = [], []
        for problem in scan_problems:
            issues.append(SourceIssue(source=source.name, message=problem))
        for raw in raw_jobs:
            try:
                enriched, fetch_problems = fetch_raw_job(raw, config, config_path)
                for problem in fetch_problems:
                    issues.append(SourceIssue(source=source.name, message=f"{raw.url}: {problem}"))
                results.append(evaluate_job(enriched, config))
            except Exception as exc:  # noqa: BLE001
                label = raw.url or raw.extra.get("position_id") or "unknown"
                issues.append(SourceIssue(source=source.name, message=f"Skipped {label}: {exc}"))

    return sorted(results, key=lambda r: (r.status != "qualified", -r.score, r.job.title or "")), issues
