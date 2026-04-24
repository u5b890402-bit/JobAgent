from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from jobagent.models import Config, Source


def project_root() -> Path:
    return Path(__file__).resolve().parents[2]


def default_config_path() -> Path:
    return project_root() / "configs" / "job-agent.json"


def load_config(path: Path) -> Config:
    with path.open("r", encoding="utf-8") as handle:
        raw = json.load(handle)
    return Config(
        sources=_parse_sources(raw.get("sources", {})),
        criteria=raw.get("criteria", {}),
        company_ratings={k: float(v) for k, v in raw.get("company_ratings", {}).items()},
        output=raw.get("output", {}),
        browser=raw.get("browser", {}),
        llm=raw.get("llm", {}),
        profile=raw.get("profile", {}),
    )


def _parse_sources(sources_raw: dict[str, Any]) -> list[Source]:
    result = []
    for name, cfg in sources_raw.items():
        enabled = bool(cfg.get("enabled", False))
        if "path" in cfg:
            result.append(Source(
                kind="file",
                name=name,
                enabled=enabled,
                path=cfg["path"],
            ))
        else:
            skip = {"enabled", "search_url", "queries", "locations"}
            result.append(Source(
                kind="query",
                name=name,
                enabled=enabled,
                search_url=cfg.get("search_url"),
                queries=list(cfg.get("queries", [])),
                locations=list(cfg.get("locations", [])),
                params={k: v for k, v in cfg.items() if k not in skip},
            ))
    return result


def resolve_path(path_text: str, *, base: Path) -> Path:
    path = Path(path_text).expanduser()
    if path.is_absolute():
        return path
    return base / path
