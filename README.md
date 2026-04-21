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

## Codebase Structure

```
src/jobagent/
├── constants.py  — shared URL templates and HTTP user-agent string
├── models.py     — AgentError, Job, SourceIssue dataclasses
├── config.py     — project_root, load_config, resolve_path
├── scanning.py   — HTTP helpers and source fetching (Microsoft API, lead file)
├── evaluation.py — text utilities, job scoring, and report writing
├── pipeline.py   — scan_jobs orchestration (ties scanning + evaluation together)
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

Fetches raw job data from all configured sources: the Microsoft Careers search API and the manual `job-leads.json` file. Returns raw dicts; no evaluation logic.

### evaluation.py

Scores and classifies each raw job against the criteria in `job-agent.json` (title, location, salary, skills, Glassdoor rating) and writes the Markdown and JSON reports. No pipeline, browser, or LLM dependencies.

### pipeline.py

Ties scanning and evaluation together: calls each source fetcher, evaluates every result, and returns a sorted `(jobs, issues)` pair. The intended replacement point when scanning or evaluation switches to an LLM-based implementation.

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

The first source implemented is Microsoft Careers. The CLI is structured so additional sources can be added later, for example:

- Gmail job-alert ingestion through Codex/Gmail connector context.
- Company career pages.
- Job boards with public search pages.
- Manual URLs pasted into a source file.

For sources without reliable salary text, JobAgent marks roles as `needs_review` rather than applying.
