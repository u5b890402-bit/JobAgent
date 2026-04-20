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
```

For browser automation commands (`login` and `apply`):

```bash
python3 -m pip install -e '.[browser]'
python3 -m playwright install chromium
```

The `scan` and `daily` commands use only the Python standard library.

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

The `apply` command opens the application page with the persistent browser profile, attempts conservative field fills and resume upload, and then pauses for human review. It does not click submit.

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
