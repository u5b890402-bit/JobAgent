from __future__ import annotations

import json
import logging
import os
import time
from typing import Any

import anthropic

from jobagent.models import Action, AgentError, Perception

log = logging.getLogger(__name__)

LLM_DEFAULT_MODEL = "claude-sonnet-4-6"
LLM_MAX_ITERATIONS = 12


def _format_history(history: list[Perception | Action]) -> str:
    """Render the interaction history as a structured text block for the prompt."""
    if not history:
        return ""
    parts = ["## Interaction history"]
    step = 1
    for entry in history:
        if isinstance(entry, Perception):
            parts.append(
                f"### Step {step} — Perception\n"
                f"Page: {entry.page_url}\n"
                f"{entry.summary}"
            )
        else:
            desc = f"next_action={entry.next_action}"
            if entry.selector:
                desc += f", selector={entry.selector!r}"
            if entry.value:
                desc += f", value={entry.value!r}"
            if entry.description:
                desc += f"\n{entry.description}"
            parts.append(f"### Step {step} — Action\n{desc}")
        step += 1
    return "\n\n".join(parts)


def _redact_images(content: list[Any]) -> list[Any]:
    """Return a copy of a content block list with image data replaced by a placeholder."""
    redacted = []
    for block in content:
        if isinstance(block, dict) and block.get("type") == "image":
            redacted.append({"type": "image", "source": {"type": "base64", "media_type": block.get("source", {}).get("media_type", ""), "data": "<redacted>"}})
        else:
            redacted.append(block)
    return redacted


def make_client(config: Any) -> tuple[anthropic.Anthropic, str]:
    """Return (client, model) from env/config. Raises AgentError if no API key."""
    api_key = os.environ.get("ANTHROPIC_API_KEY") or config.llm.get("api_key", "")
    if not api_key:
        raise AgentError("Set ANTHROPIC_API_KEY env var or config.llm.api_key for LLM form filling.")
    model = config.llm.get("model", LLM_DEFAULT_MODEL)
    return anthropic.Anthropic(api_key=api_key), model


# ---------------------------------------------------------------------------
# Form-filling tool (apply command)
# ---------------------------------------------------------------------------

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

_FILL_SYSTEM_PROMPT = (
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


def ask_llm_for_actions(
    aria: str,
    screenshot_b64: str,
    profile: dict[str, Any],
    error_context: str,
    client: anthropic.Anthropic,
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
    log.debug("ask_llm_for_actions input: %s", json.dumps(_redact_images(user_parts), indent=2))
    response = client.messages.create(
        model=model,
        max_tokens=2048,
        system=[{"type": "text", "text": _FILL_SYSTEM_PROMPT, "cache_control": {"type": "ephemeral"}}],
        tools=[_FILL_TOOL],
        tool_choice={"type": "tool", "name": "fill_form"},
        messages=[{"role": "user", "content": user_parts}],
    )
    for block in response.content:
        if block.type == "tool_use" and block.name == "fill_form":
            actions = block.input.get("actions", [])
            log.debug("ask_llm_for_actions output: %s", json.dumps(actions, indent=2))
            return actions
    log.debug("ask_llm_for_actions output: no fill_form tool call in response")
    return [{"action": "done", "summary": "No tool call in response"}]


# ---------------------------------------------------------------------------
# Combined browser-control tool — planning + job updates + navigation in one call
# ---------------------------------------------------------------------------

_CONTROL_BROWSER_TOOL: dict[str, Any] = {
    "name": "control_browser",
    "description": (
        "Called every step. State your plan, report any job data visible on the current page, "
        "report any problems, then specify the next browser action."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "ultimate_goal": {
                "type": "string",
                "description": "Your overall objective for this browsing session.",
            },
            "high_level_plan": {
                "type": "string",
                "description": "Your overall plan for achieving the ultimate goal.",
            },
            "current_goal": {
                "type": "string",
                "description": "What you are trying to achieve with the next browser action and why.",
            },
            "job_updates": {
                "type": "array",
                "description": (
                    "Job data visible on the current page. "
                    "Include only fields visible right now. "
                    "Omit this field entirely if there is no new or updated information."
                ),
                "items": {
                    "type": "object",
                    "properties": {
                        "url": {"type": "string", "description": "Absolute URL to the job detail page — unique identifier"},
                        "title": {"type": "string"},
                        "company": {"type": "string"},
                        "locations": {"type": "array", "items": {"type": "string"}},
                        "apply_url": {"type": "string"},
                        "salary_lower": {"type": "integer", "description": "Annual base salary lower bound in USD, if explicitly stated"},
                        "salary_upper": {"type": "integer", "description": "Annual base salary upper bound in USD, if explicitly stated"},
                        "glassdoor_rating": {"type": "number"},
                        "posted_at": {"type": "string", "description": "ISO date string if visible"},
                        "content": {"type": "string", "description": "Job description and requirements text visible in the current view"},
                    },
                    "required": ["url"],
                },
            },
            "problems": {
                "type": "array",
                "description": "Problems encountered this step (login walls, broken layout, missing data). Omit if none.",
                "items": {"type": "string"},
            },
            "action": {
                "type": "string",
                "enum": ["click", "fill", "scroll_down", "go_back", "skip", "done"],
                "description": (
                    "'click' an element (pagination, 'Show more', etc.), "
                    "'fill' text into a search or filter field, "
                    "'scroll_down' to reveal more content, "
                    "'go_back' to navigate to the previous page, "
                    "'skip' to take no action this step (e.g. waiting for content to load), "
                    "or 'done' when no further navigation is needed."
                ),
            },
            "selector": {"type": "string", "description": "CSS selector for the element to click or fill."},
            "value": {"type": "string", "description": "Text to type when action is 'fill'."},
            "reason": {"type": "string", "description": "Reason for choosing 'done' or 'skip'."},
            "page_summary": {
                "type": "string",
                "description": (
                    "A concise summary (≤ 300 words) of what is currently visible on the page: "
                    "page type, key content (job titles, descriptions, navigation state), "
                    "and available interactive elements."
                ),
            },
        },
        "required": ["ultimate_goal", "high_level_plan", "current_goal", "action", "page_summary"],
    },
}


def _format_plan(plan: dict[str, str]) -> str:
    return (
        f"## Plan from previous step\n"
        f"**Ultimate goal:** {plan['ultimate_goal']}\n"
        f"**High-level plan:** {plan['high_level_plan']}\n"
        f"**Current goal:** {plan['current_goal']}"
    )


# System prompt used when browsing a search source (may navigate between listing and detail pages)
_SCAN_SYSTEM_PROMPT = (
    "You are a job-search agent. Your ultimate goal is to collect up to 10 job listings "
    "with complete details (title, company, locations, salary, and full description) from this site.\n\n"
    "You receive the page ARIA snapshot and a screenshot at each step. "
    "At every step you must call control_browser exactly once.\n\n"
    "Rules:\n"
    "- Fill in job_updates with any job data visible on the current page. "
    "Use the job URL as the unique key. Include all fields visible right now. "
    "Omit job_updates entirely if there is no new information.\n"
    "- URLs must be absolute (start with https://). Resolve relative paths against the page origin.\n"
    "- Do not extract salary bounds unless they are explicitly stated as annual base pay in USD.\n"
    "- Use action='done' when you have collected 10 jobs with full details or have exhausted all listings.\n"
    "- Use action='skip' if you need to wait for content to load.\n"
    "- List any problems encountered in the problems field.\n"
)

# System prompt used when fetching details for a single job URL (file-source fallback)
_DETAIL_SYSTEM_PROMPT = (
    "You are extracting complete details from a single job posting page. "
    "Your ultimate goal is to collect the full job description, title, company, locations, "
    "salary, and apply URL.\n\n"
    "You receive the page ARIA snapshot and a screenshot at each step. "
    "At every step you must call control_browser exactly once.\n\n"
    "Rules:\n"
    "- Fill in job_updates as soon as any fields are visible; do not wait until done.\n"
    "- The content field should contain all job description and requirements text visible now.\n"
    "- Scroll or click 'Show more' / 'Read more' links to reveal the full description.\n"
    "- Extract salary bounds only if explicitly stated as annual base pay in USD.\n"
    "- List each distinct work location separately in the locations array.\n"
    "- Omit fields not present on the page rather than guessing.\n"
    "- Use action='done' when you have collected all available fields.\n"
    "- List any problems encountered in the problems field.\n"
)


def _ask_llm_step(
    aria: str,
    screenshot_b64: str,
    page_url: str,
    client: anthropic.Anthropic,
    model: str,
    system_prompt: str,
    label: str,
    history: list[Perception | Action] | None,
    job_data: dict[str, dict[str, Any]] | None,
    plan: dict[str, str] | None,
    fn_name: str,
) -> tuple[list[dict[str, Any]], str, str | None, str | None, list[str], dict[str, str] | None, str]:
    """Shared implementation for one LLM step.
    Returns (job_updates, next_action, selector, value, problems, plan, page_summary).
    """
    turn = len(history) // 2 + 1 if history else 1
    user_content: list[Any] = []
    if history:
        user_content.append({"type": "text", "text": _format_history(history)})
    if plan:
        user_content.append({"type": "text", "text": _format_plan(plan)})
    if job_data is not None:
        job_data_summary = {url: {k: v for k, v in fields.items() if k != "content"} for url, fields in job_data.items()}
        user_content.append({"type": "text", "text": f"## Jobs collected so far ({len(job_data)}):\n{json.dumps(job_data_summary, indent=2)}"})
    label_line = f"Source: {label}\n" if label else ""
    user_content += [
        {"type": "text", "text": f"{label_line}Current page URL: {page_url}\nCurrent ARIA snapshot:\n{aria}"},
        {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": screenshot_b64}},
        {"type": "text", "text": "Call control_browser now."},
    ]
    log.debug("\n\n\n[turn %d] %s input: %s", turn, fn_name, json.dumps(_redact_images(user_content), indent=2))

    for attempt in range(4):
        try:
            response = client.messages.create(
                model=model,
                max_tokens=8192,
                system=[{"type": "text", "text": system_prompt, "cache_control": {"type": "ephemeral"}}],
                tools=[_CONTROL_BROWSER_TOOL],
                tool_choice={"type": "tool", "name": "control_browser"},
                messages=[{"role": "user", "content": user_content}],
            )
            break
        except (anthropic.InternalServerError, anthropic.APITimeoutError) as exc:
            if attempt == 3:
                raise AgentError(f"LLM error during {fn_name} after 4 attempts: {exc}") from exc
            delay = 10 * 2 ** attempt
            log.warning("%s: API overloaded, retrying in %ds (attempt %d/4)", fn_name, delay, attempt + 1)
            time.sleep(delay)
        except Exception as exc:
            log.error("%s: unexpected error: %s", fn_name, exc)
            raise AgentError(f"LLM error during {fn_name}: {exc}") from exc

    job_updates: list[dict[str, Any]] = []
    next_action, selector, value, new_plan = "skip", None, None, None
    problems: list[str] = []
    page_summary: str = ""
    for block in response.content:
        if block.type != "tool_use" or block.name != "control_browser":
            continue
        inp = block.input
        new_plan = {
            "ultimate_goal": inp.get("ultimate_goal", ""),
            "high_level_plan": inp.get("high_level_plan", ""),
            "current_goal": inp.get("current_goal", ""),
        }
        job_updates = inp.get("job_updates") or []
        problems = [str(p) for p in (inp.get("problems") or [])]
        next_action = inp.get("action", "skip")
        selector = inp.get("selector")
        value = inp.get("value")
        page_summary = inp.get("page_summary", "")
    log.debug(
        "[turn %d] %s output: %d updates, action=%s, selector=%s, problems=%s\ncurrentPlan=%s\ncurrentGoal=%s",
        turn, fn_name, len(job_updates), next_action, selector, problems,
        new_plan.get("high_level_plan", "") if new_plan else "",
        new_plan.get("current_goal", "") if new_plan else "",
    )
    log.debug("[turn %d] %s response usage: %s", turn, fn_name, response.usage.model_dump_json())
    return job_updates, next_action, selector, value, problems, new_plan, page_summary


def ask_llm_to_scan_jobs(
    aria: str,
    screenshot_b64: str,
    page_url: str,
    source_name: str,
    client: anthropic.Anthropic,
    model: str,
    history: list[Perception | Action] | None = None,
    job_data: dict[str, dict[str, Any]] | None = None,
    plan: dict[str, str] | None = None,
) -> tuple[list[dict[str, Any]], str, str | None, str | None, list[str], dict[str, str] | None, str]:
    """Returns (job_updates, next_action, selector, value, problems, plan, page_summary)."""
    return _ask_llm_step(
        aria, screenshot_b64, page_url, client, model,
        _SCAN_SYSTEM_PROMPT, source_name,
        history, job_data, plan, "ask_llm_to_scan_jobs",
    )


def ask_llm_to_extract_job(
    aria: str,
    screenshot_b64: str,
    page_url: str,
    client: anthropic.Anthropic,
    model: str,
    history: list[Perception | Action] | None = None,
    job_data: dict[str, dict[str, Any]] | None = None,
    plan: dict[str, str] | None = None,
) -> tuple[list[dict[str, Any]], str, str | None, str | None, list[str], dict[str, str] | None, str]:
    """Returns (job_updates, next_action, selector, value, problems, plan, page_summary)."""
    return _ask_llm_step(
        aria, screenshot_b64, page_url, client, model,
        _DETAIL_SYSTEM_PROMPT, "",
        history, job_data, plan, "ask_llm_to_extract_job",
    )
