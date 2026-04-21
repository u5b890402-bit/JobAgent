from __future__ import annotations

from dataclasses import dataclass


class AgentError(RuntimeError):
    """Raised when the agent cannot safely continue."""


@dataclass(frozen=True)
class Job:
    source: str
    company: str
    title: str
    position_id: str
    display_id: str | None
    locations: list[str]
    url: str
    apply_url: str | None
    posted_at: str | None
    content: str
    salary_lower: int | None
    salary_upper: int | None
    glassdoor_rating: float | None
    ai_match: bool
    skill_matches: list[str]
    status: str
    reasons: list[str]
    score: int


@dataclass(frozen=True)
class SourceIssue:
    source: str
    message: str
