from __future__ import annotations

import json
import os
from typing import Any

import anthropic

from jobagent.models import AgentError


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


def make_client(config: dict[str, Any]) -> tuple[anthropic.Anthropic, str]:
    """Return (client, model) from env/config. Raises AgentError if no API key."""
    api_key = os.environ.get("ANTHROPIC_API_KEY") or config.get("llm", {}).get("api_key", "")
    if not api_key:
        raise AgentError("Set ANTHROPIC_API_KEY env var or config.llm.api_key for LLM form filling.")
    model = config.get("llm", {}).get("model", LLM_DEFAULT_MODEL)
    return anthropic.Anthropic(api_key=api_key), model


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
