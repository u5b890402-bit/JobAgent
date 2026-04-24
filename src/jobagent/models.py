from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


class AgentError(RuntimeError):
    """Raised when the agent cannot safely continue."""


@dataclass(frozen=True)
class Source:
    kind: str       # "file" | "query"
    name: str       # matches the config key, e.g. "microsoft", "lead_file"
    enabled: bool
    path: str | None = None                              # file sources
    search_url: str | None = None                        # query sources
    queries: list[str] = field(default_factory=list)    # query sources
    locations: list[str] = field(default_factory=list)
    params: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class RawJob:
    url: str
    source_name: str
    apply_url: str | None = None
    title: str | None = None
    company: str | None = None
    locations: list[str] = field(default_factory=list)
    content: str | None = None          # None = not yet fetched
    salary_lower: int | None = None
    salary_upper: int | None = None
    glassdoor_rating: float | None = None
    posted_at: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class EvaluationResult:
    job: RawJob
    status: str     # "qualified" | "needs_review" | "rejected"
    score: int
    reasons: list[str]
    skill_matches: list[str]
    ai_match: bool
    salary_lower: int | None    # resolved: from RawJob or extracted from content
    salary_upper: int | None


@dataclass
class Perception:
    page_url: str
    summary: str = ""   # ≤300-word LLM summary of what was visible on the page


@dataclass
class Action:
    next_action: str            # "click" | "scroll_down" | "fill" | "done"
    selector: str | None = None
    value: str | None = None
    description: str = ""      # what was collected or extracted in this step


@dataclass(frozen=True)
class SourceIssue:
    source: str
    message: str


@dataclass(frozen=True)
class Config:
    sources: list[Source]
    criteria: dict[str, Any]
    company_ratings: dict[str, float]
    output: dict[str, Any]
    browser: dict[str, Any]
    llm: dict[str, Any]
    profile: dict[str, Any]
