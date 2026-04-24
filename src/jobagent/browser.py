from __future__ import annotations

import base64
import json
import logging
import re
from pathlib import Path
from typing import Any

from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright, Page

from jobagent.config import resolve_path
from jobagent.llm import LLM_MAX_ITERATIONS, ask_llm_for_actions, make_client

log = logging.getLogger(__name__)

_STEALTH_ARGS = [
    "--disable-blink-features=AutomationControlled",
    "--no-first-run",
    "--no-default-browser-check",
]
_STEALTH_SCRIPT = "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"


# ---------------------------------------------------------------------------
# Browser context
# ---------------------------------------------------------------------------

def browser_context(config: Any, config_path: Path):
    root = config_path.resolve().parents[1]
    profile_dir = resolve_path(config.browser["profile_dir"], base=root)
    profile_dir.mkdir(parents=True, exist_ok=True)
    pw = sync_playwright().start()
    try:
        launch_kwargs: dict[str, Any] = {
            "headless": bool(config.browser.get("headless", False)),
            "args": _STEALTH_ARGS,
            "ignore_default_args": ["--enable-automation"],
        }
        try:
            context = pw.chromium.launch_persistent_context(
                str(profile_dir),
                channel="chrome",
                **launch_kwargs,
            )
        except Exception:
            context = pw.chromium.launch_persistent_context(
                str(profile_dir),
                **launch_kwargs,
            )
        context.add_init_script(_STEALTH_SCRIPT)
        return pw, context
    except Exception:
        pw.stop()
        raise


# ---------------------------------------------------------------------------
# LLM form-filling loop
# ---------------------------------------------------------------------------

def capture_page_state(page: Page) -> tuple[str, str]:
    """Returns (aria_snapshot_text, screenshot_base64_jpeg)."""
    try:
        aria = page.locator("body").aria_snapshot()
    except Exception:
        try:
            snap = page.accessibility.snapshot()
            aria = json.dumps(snap, indent=2)
        except Exception:
            aria = "(accessibility snapshot unavailable)"
    screenshot_bytes = page.screenshot(type="jpeg", quality=60, full_page=False)
    return aria, base64.standard_b64encode(screenshot_bytes).decode()


def execute_actions(
    page: Page,
    actions: list[dict[str, Any]],
    config: dict[str, Any],
) -> tuple[list[str], list[str], bool, str]:
    """Returns (filled, skipped, should_stop, stop_or_error_msg)."""
    filled: list[str] = []
    skipped: list[str] = []
    errors: list[str] = []

    for act in actions:
        kind = act.get("action")
        if kind in ("done", "needs_human"):
            reason = act.get("reason") or act.get("summary") or ""
            return filled, skipped, True, f"{kind}: {reason}"
        if kind == "skip":
            skipped.append(f"{act.get('field', '?')}: {act.get('reason', '')}")
            continue
        selector = act.get("selector", "")
        value = act.get("value", "")
        try:
            if kind == "fill":
                page.locator(selector).first.fill(value, timeout=2000)
                filled.append(f"{selector}={value[:40]}")
            elif kind == "select":
                page.locator(selector).first.select_option(label=value, timeout=2000)
                filled.append(f"{selector}={value}")
            elif kind == "click":
                page.locator(selector).first.click(timeout=2000)
                filled.append(f"click:{selector}")
            elif kind == "upload":
                path = act.get("path") or config.profile.get("resume_path", "")
                if path and Path(path).exists():
                    page.locator(selector).first.set_input_files(path, timeout=2000)
                    filled.append(f"upload:{selector}")
        except PlaywrightTimeoutError:
            errors.append(f"Timeout: {kind} {selector!r}")
        except Exception as exc:
            errors.append(f"Error on {kind} {selector!r}: {exc}")

    return filled, skipped, False, "\n".join(errors)


_ARIA_ROLE_SELECTOR_RE = re.compile(r'^(\w+)\[aria-label=\\?["\'](.+?)\\?["\']\](?::nth-of-type\((\d+)\))?')


def _resolve_locator(page: Page, selector: str):
    """Return a Playwright locator for selector.

    When the model writes ``tag[aria-label="..."]:nth-of-type(N)`` (a pattern
    that breaks on elements with ``role="tag"`` but a different HTML tag),
    translate it to ``get_by_role(tag, name=...).nth(N-1)`` instead.
    """
    m = _ARIA_ROLE_SELECTOR_RE.match(selector)
    if m:
        role, name, nth_str = m.group(1), m.group(2), m.group(3)
        loc = page.get_by_role(role, name=name)  # type: ignore[arg-type]
        return loc.nth(int(nth_str) - 1) if nth_str else loc.first
    return page.locator(selector).first


def execute_scan_action(page: Page, action: str, selector: str | None, value: str | None) -> bool:
    """Execute one scan-loop browser action. Returns True if the loop should stop."""
    try:
        if action == "done":
            return True
        if action == "click" and selector:
            _resolve_locator(page, selector).click(timeout=10000)
            page.wait_for_load_state("domcontentloaded", timeout=10000)
        elif action == "fill" and selector:
            page.locator(selector).first.fill(value or "", timeout=3000)
            page.keyboard.press("Enter")
            page.wait_for_load_state("domcontentloaded", timeout=10000)
        elif action == "scroll_down":
            page.evaluate("window.scrollBy(0, window.innerHeight)")
        elif action == "go_back":
            page.go_back(wait_until="domcontentloaded", timeout=10000)
        return False
    except Exception as exc:
        logging.exception("Exception executing action %r %r", action, selector, exc_info=exc)
        return True


def llm_fill_loop(page: Page, config: Any) -> list[str]:
    client, model = make_client(config)
    profile = config.profile
    all_filled: list[str] = []
    error_context = ""

    for _ in range(LLM_MAX_ITERATIONS):
        page.wait_for_timeout(800)
        aria, screenshot_b64 = capture_page_state(page)
        actions = ask_llm_for_actions(aria, screenshot_b64, profile, error_context, client, model)
        filled, skipped, stop, msg = execute_actions(page, actions, config)
        all_filled.extend(filled)
        if stop:
            label = "paused — human input needed" if msg.startswith("needs_human") else "done"
            print(f"LLM filler {label}: {msg}")
            break
        error_context = msg
        if not filled and not skipped:
            break

    return all_filled
