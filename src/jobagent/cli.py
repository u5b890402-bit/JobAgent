from __future__ import annotations

import argparse
import datetime
import logging
import sys
from pathlib import Path

from jobagent.config import default_config_path, load_config, resolve_path
from jobagent.constants import MICROSOFT_APPLY_URL
from jobagent.evaluation import write_reports
from jobagent.models import AgentError
from jobagent.pipeline import scan_jobs

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logging.getLogger("jobagent.llm").setLevel(logging.DEBUG)


def _setup_file_logging(config_path: Path) -> None:
    try:
        config = load_config(config_path)
        root = config_path.resolve().parents[1]
        log_dir = resolve_path(config.output["state_dir"], base=root) / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        handler = logging.FileHandler(log_dir / f"job-agent-{stamp}.log", encoding="utf-8")
        handler.setLevel(logging.DEBUG)
        handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
        logging.getLogger().addHandler(handler)
    except Exception as exc:
        logging.warning("Could not set up file logging: %s", exc)

def command_login(args: argparse.Namespace) -> int:
    from jobagent.browser import browser_context

    config_path = Path(args.config)
    config = load_config(config_path)
    pw, context = browser_context(config, config_path)
    page = context.pages[0] if context.pages else context.new_page()
    page.goto("https://apply.careers.microsoft.com/careers/profile", wait_until="domcontentloaded")
    print("Browser opened with the persistent JobAgent profile.")
    print("Log in using your Google-backed Microsoft Careers account, then return here and press Enter.")
    input()
    context.close()
    pw.stop()
    print("Saved browser session for future runs.")
    return 0


def command_apply(args: argparse.Namespace) -> int:
    from jobagent.browser import browser_context, llm_fill_loop

    config_path = Path(args.config)
    config = load_config(config_path)
    if not config.output.get("review_before_submit", True):
        raise AgentError("Refusing to apply because review_before_submit is not enabled.")

    apply_url = args.apply_url
    if args.position_id:
        apply_url = MICROSOFT_APPLY_URL.format(position_id=args.position_id)
    if not apply_url:
        raise AgentError("Provide --position-id or --apply-url.")

    pw, context = browser_context(config, config_path)
    try:
        page = context.pages[0] if context.pages else context.new_page()
        page.goto(apply_url, wait_until="domcontentloaded")
        page.wait_for_timeout(3000)
        filled = llm_fill_loop(page, config)
        print(f"Opened application: {apply_url}")
        print(f"LLM-filled fields: {', '.join(filled) if filled else 'none'}")
        print("Review the application in the browser. This command will not submit it.")
        print("Press Enter here when you are done reviewing or want to close the browser context.")
        input()
    finally:
        context.close()
        pw.stop()
    return 0


def command_scan(args: argparse.Namespace) -> int:
    config_path = Path(args.config)
    config = load_config(config_path)
    results, issues = scan_jobs(config, config_path)
    md_path, json_path = write_reports(results, issues, config, config_path)
    print(f"Scanned {len(results)} jobs.")
    print(f"Report: {md_path}")
    print(f"JSON: {json_path}")
    if issues:
        print("Source issues:")
        for issue in issues:
            print(f"- {issue.source}: {issue.message}")
    qualified = [r for r in results if r.status == "qualified"]
    if qualified:
        print("Qualified jobs:")
        for r in qualified[:10]:
            salary = f"${r.salary_upper:,}" if r.salary_upper else "unknown salary"
            print(f"- {r.job.title} | {', '.join(r.job.locations)} | {salary} | {r.job.apply_url}")
    else:
        print("No fully qualified jobs found. Check the report for roles needing salary/company review.")
    return 0


def command_daily(args: argparse.Namespace) -> int:
    return command_scan(args)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Review-before-submit job search and application agent")
    parser.add_argument("--config", default=str(default_config_path()), help="Path to job-agent JSON config")
    subparsers = parser.add_subparsers(dest="command", required=True)

    subparsers.add_parser("login", help="Open a persistent browser profile for one-time login")
    subparsers.add_parser("scan", help="Scan configured job sources and write reports")
    subparsers.add_parser("daily", help="Run the daily scan workflow")

    apply_parser = subparsers.add_parser("apply", help="Open and LLM-prefill an application for human review")
    apply_parser.add_argument("--position-id", help="Microsoft position id")
    apply_parser.add_argument("--apply-url", help="Direct application URL")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    _setup_file_logging(Path(args.config))
    try:
        if args.command == "login":
            return command_login(args)
        if args.command == "scan":
            return command_scan(args)
        if args.command == "daily":
            return command_daily(args)
        if args.command == "apply":
            return command_apply(args)
        raise AgentError(f"Unknown command: {args.command}")
    except AgentError as exc:
        print(f"jobagent: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("Interrupted.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
