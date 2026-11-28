"""Data shapes used by the clip planner."""

from typing import Literal

from pydantic import BaseModel, model_validator


class PlanningError(Exception):
    """Clip planning cannot run (for example, no transcript)."""


class DurationRules(BaseModel):
    min_seconds: float = 90.0
    preferred_seconds: float = 120.0
    max_seconds: float = 180.0
    hard_max_seconds: float = 180.0

    @model_validator(mode="after")
    def _check_order(self) -> "DurationRules":
        if not (
            0
            < self.min_seconds
            <= self.preferred_seconds
            <= self.max_seconds
            <= self.hard_max_seconds
        ):
            raise ValueError(
                "Clip lengths must follow: 0 < min <= preferred <= max <= hard max "
                f"(got {self.min_seconds}, {self.preferred_seconds}, "
                f"{self.max_seconds}, {self.hard_max_seconds})"
            )
        return self


class PlannedClip(BaseModel):
    id: str
    kind: Literal["sequential", "highlight"]
    part_number: int | None = None
    rank: int | None = None
    first_sentence: int  # index of first sentence (inclusive)
    last_sentence: int  # index of last sentence (inclusive)
    start: float
    end: float
    text: str
    engagement_score: float = 0.0
    confidence: float = 0.0
    explanation: list[str] = []
    quality_flags: list[str] = []
    overlaps: list[str] = []
    title: str = ""
    hook: str = ""
    topic: str = ""
    summary: str = ""

    @property
    def duration(self) -> float:
        return round(self.end - self.start, 3)
