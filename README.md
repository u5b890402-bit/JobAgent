# JobAgent

JobAgent is a local, review-before-submit job search and application assistant.

It is designed for this workflow:

1. Scan configured sources for jobs that match Li-An Ding's criteria.
2. Write a Markdown report and JSON report under `var/job-agent/reports/`.
3. Create review packets for qualified jobs under `var/job-agent/review-packets/`.
4. Open application pages in a persistent browser profile when requested.
5. Never submit an application automatically.

## Current Criteria

Configured in `configs/job-agent.json`:

- Title or content must include `software engineer`.
- Location must be Seattle, Bellevue, Redmond, Bothell, Shoreline, or nearby.
- Public base-salary upper bound must be greater than `$200,000`.
- Requirements should match the resume/profile skills, especially backend, distributed systems, Java, Python, TypeScript, AWS, APIs, data pipelines, LLM, or AI.
- AI-related roles are preferred.
- Companies with Glassdoor rating `4.0+` are preferred.

## Install

From this directory:

```bash
python3 -m pip install -e .
python3 -m playwright install chromium
export ANTHROPIC_API_KEY=sk-ant-...
```

## Commands

Scan jobs and write reports:

```bash
PYTHONPATH=src python3 -m jobagent.cli scan
```

Daily workflow, intended for Codex automation:

```bash
PYTHONPATH=src python3 -m jobagent.cli daily
```

If a configured source is temporarily unavailable, the daily workflow still writes
a report and records the problem under `Source Issues` instead of aborting.

Open a persistent browser profile for one-time login:

```bash
PYTHONPATH=src python3 -m jobagent.cli login
```

Open a Microsoft application for review and safe prefill:

```bash
PYTHONPATH=src python3 -m jobagent.cli apply --position-id 1970393556859304
```

The `apply` command opens the application page with the persistent browser profile, uses an LLM to read the page and fill fields from the candidate profile, then pauses for human review. It does not click submit.

## Object Model

Data flows through three core types:

- **`Source`** — a configured job source: either a `"file"` (local JSON) or a `"query"` (API or job board search). Parsed from `configs/job-agent.json` by `load_config`. Carries kind, name, enabled flag, and source-specific fields (path, queries, locations, params).

- **`RawJob`** — the raw details of a single job as retrieved from a source. Always has a `url`. All other fields are optional; `content=None` means the full page has not yet been fetched. `salary_lower`/`salary_upper`/`glassdoor_rating` may be pre-populated by the source (e.g. from the lead file) or left `None` for evaluation to extract from page content.

- **`EvaluationResult`** — the output of evaluating a `RawJob` against the configured criteria. Embeds the original `RawJob` and adds `status` (`qualified` / `needs_review` / `rejected`), `score`, `reasons`, `skill_matches`, `ai_match`, and resolved `salary_lower`/`salary_upper`.

**`Config`** is also a typed dataclass produced by `load_config`, replacing the raw config dict throughout the codebase. It exposes typed fields: `sources`, `criteria`, `company_ratings`, `output`, `browser`, `llm`, `profile`.

## Codebase Structure

```
src/jobagent/
├── constants.py  — shared URL templates and HTTP user-agent string
├── models.py     — Source, RawJob, EvaluationResult, Config, SourceIssue, AgentError
├── config.py     — load_config (returns Config), resolve_path
├── scanning.py   — HTTP helpers, source fetchers, fetch_raw_job stub
├── evaluation.py — text utilities, evaluate_job, write_reports
├── pipeline.py   — scan_jobs orchestration (Source → RawJob → EvaluationResult)
├── llm.py        — Anthropic client, tool schema, system prompt, ask_llm_for_actions
├── browser.py    — Playwright browser context and LLM-driven form-filling loop
└── cli.py        — argument parsing and command dispatch (thin)
```

Dependencies flow in one direction:

```
constants ← models ← config ← scanning ← evaluation ← pipeline ← cli
                                                                  ↑
                               llm ← browser ──────────────────────
```

### constants.py

URL templates for Microsoft Careers search, job pages, and apply links, plus the shared HTTP user-agent string. No imports from other jobagent modules — safe to import from anywhere.

### scanning.py

Converts each `Source` into a list of `RawJob` objects. `microsoft_search(source)` queries the Microsoft Careers API; `lead_file_jobs(source, config_path)` reads the manual JSON file. `fetch_raw_job(job)` is a stub that fetches the job's URL and populates `content`; the future implementation will use an LLM-driven browser to extract structured details.

### evaluation.py

`evaluate_job(raw, config)` scores a `RawJob` against the configured criteria and returns an `EvaluationResult`. Prefers salary and rating values already on the `RawJob`; extracts them from `content` as a fallback. `write_reports` renders results to Markdown and JSON and writes per-job review packets for qualified roles.

### pipeline.py

`scan_jobs(config, config_path)` iterates over all enabled `Source` objects, dispatches to the appropriate fetcher, enriches each `RawJob` via `fetch_raw_job`, evaluates it, and returns a sorted `(results, issues)` pair. Adding a new source type requires only a new branch in `_fetch_source`.

### llm.py

All Anthropic API interaction: client construction, the `fill_form` tool schema, the system prompt, and `ask_llm_for_actions`. Swap this file to change the model or provider without touching browser logic.

### browser.py

Manages a persistent, stealth-mode Chrome profile via Playwright. The `apply` command drives an agentic loop: each iteration captures the page's ARIA snapshot and a screenshot, sends both to the LLM via `llm.py`, and executes the structured action list the model returns (`fill`, `select`, `click`, `upload`). The loop continues until the model signals `done` or `needs_human`.

## State

Local run state is intentionally ignored by git:

- `.job-agent/browser-profile/`: persistent browser cookies/session.
- `var/job-agent/reports/`: Markdown and JSON scan reports.
- `var/job-agent/review-packets/`: per-application review packets.

## Adding More Sources

Sources are declared in `configs/job-agent.json` under `"sources"` and parsed into typed `Source` objects by `load_config`. To add a new source:

1. Add an entry to `"sources"` in `configs/job-agent.json` with `"enabled": true` and the appropriate fields (`"path"` for file sources; `"queries"`, `"locations"`, and any extra params for query sources).
2. Add a fetcher function in `scanning.py` that accepts a `Source` and returns `list[RawJob]`.
3. Add a branch in `pipeline._fetch_source` to dispatch to the new fetcher.

Planned sources include Gmail job-alert ingestion, company career pages, and public job boards. For sources without reliable salary text, JobAgent marks roles as `needs_review` rather than rejecting them.
