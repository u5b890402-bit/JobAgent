from __future__ import annotations

from pathlib import Path
from typing import Any

from jobagent.evaluation import clean_text, evaluate_job, evaluate_lead_file_job
from jobagent.models import AgentError, Job, SourceIssue
from jobagent.scanning import fetch_microsoft_page_content, lead_file_jobs, microsoft_search, source_issue_message


def scan_jobs(config: dict[str, Any], config_path: Path) -> tuple[list[Job], list[SourceIssue]]:
    """Fetch from all sources and evaluate each job. Returns sorted (jobs, issues)."""
    jobs: list[Job] = []
    issues: list[SourceIssue] = []

    if config.get("sources", {}).get("microsoft", {}).get("enabled", False):
        try:
            raw_jobs = microsoft_search(config)
        except AgentError as exc:
            issues.append(SourceIssue(source="microsoft", message=source_issue_message("Microsoft Careers", exc)))
            raw_jobs = []
        for raw in raw_jobs:
            try:
                position_id = str(raw.get("id"))
                content = " ".join([clean_text(raw), fetch_microsoft_page_content(position_id)])
                jobs.append(evaluate_job(source="microsoft", company="Microsoft", raw=raw, content=content, config=config))
            except Exception as exc:  # noqa: BLE001
                issues.append(SourceIssue(source="microsoft", message=f"Skipped job {raw.get('id') or 'unknown'}: {exc}"))

    for raw in lead_file_jobs(config, config_path):
        try:
            jobs.append(evaluate_lead_file_job(raw, config))
        except Exception as exc:  # noqa: BLE001
            issue_id = raw.get("id") or raw.get("title") or "unknown"
            issues.append(SourceIssue(source="lead_file", message=f"Skipped lead {issue_id}: {exc}"))

    return sorted(jobs, key=lambda job: (job.status != "qualified", -job.score, job.title)), issues
