from __future__ import annotations

from pathlib import Path

from jobagent.evaluation import evaluate_job
from jobagent.models import AgentError, Config, EvaluationResult, RawJob, Source, SourceIssue
from jobagent.scanning import fetch_raw_job, lead_file_jobs, microsoft_search, source_issue_message


def _fetch_source(source: Source, config_path: Path) -> list[RawJob]:
    if source.kind == "file":
        return lead_file_jobs(source, config_path)
    if source.kind == "query" and source.name == "microsoft":
        return microsoft_search(source)
    raise AgentError(f"Unknown source: {source.kind}/{source.name}")


def scan_jobs(config: Config, config_path: Path) -> tuple[list[EvaluationResult], list[SourceIssue]]:
    """Fetch from all enabled sources, enrich, and evaluate each job."""
    results: list[EvaluationResult] = []
    issues: list[SourceIssue] = []

    for source in config.sources:
        if not source.enabled:
            continue
        try:
            raw_jobs = _fetch_source(source, config_path)
        except AgentError as exc:
            issues.append(SourceIssue(source=source.name, message=source_issue_message(source.name, exc)))
            raw_jobs = []
        for raw in raw_jobs:
            try:
                enriched = fetch_raw_job(raw)
                results.append(evaluate_job(enriched, config))
            except Exception as exc:  # noqa: BLE001
                label = raw.url or raw.extra.get("position_id") or "unknown"
                issues.append(SourceIssue(source=source.name, message=f"Skipped {label}: {exc}"))

    return sorted(results, key=lambda r: (r.status != "qualified", -r.score, r.job.title or "")), issues
