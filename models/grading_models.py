"""Structured output models for the Grading Teacher.

Scoring rules:
  * Each question has marks (full marks) and awarded_marks (earned marks).
  * The total is on a 100-point scale: percent_score = awarded / raw total × 100.
  * awarded_marks is always clamped to [0, marks] to prevent out-of-range scores from the model.
"""

from __future__ import annotations

from enum import Enum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator


class GradingStatus(str, Enum):
    CORRECT = "correct"
    PARTIAL = "partial"
    INCORRECT = "incorrect"
    UNANSWERED = "unanswered"


class QuestionGrade(BaseModel):
    """Grading result for a single question."""

    model_config = ConfigDict(extra="ignore")

    question_id: str
    user_answer: str = ""
    standard_answer: str
    full_marks: float = Field(..., gt=0)
    awarded_marks: float = Field(default=0.0, ge=0)
    grading_status: GradingStatus = GradingStatus.INCORRECT
    explanation: str = ""
    knowledge_point: str | None = None
    #: Basis for partial credit (required for short answers, optional otherwise)
    score_basis: str | None = None

    @field_validator("awarded_marks", mode="after")
    @classmethod
    def _clamp(cls, value: float, info: Any) -> float:
        full = info.data.get("full_marks")
        if full is not None and value > full:
            return round(float(full), 2)
        return round(float(value), 2)

    @property
    def ratio(self) -> float:
        return (self.awarded_marks / self.full_marks) if self.full_marks else 0.0


class WeakPoint(BaseModel):
    """A weak knowledge point."""

    model_config = ConfigDict(extra="ignore")

    knowledge_point: str
    chapter: str | None = None
    total_marks: float = 0.0
    lost_marks: float = 0.0
    mastery: float = Field(default=0.0, ge=0, le=1, description="Score ratio")
    question_ids: list[str] = Field(default_factory=list)

    @property
    def is_weak(self) -> bool:
        return self.mastery < 0.6


class StudyRecommendation(BaseModel):
    """A study recommendation entry."""

    model_config = ConfigDict(extra="ignore")

    knowledge_point: str
    advice: str
    priority: int = Field(default=3, ge=1, le=5, description="1 is highest")
    related_chapter: str | None = None


class GradingReport(BaseModel):
    """Complete grading report."""

    model_config = ConfigDict(extra="ignore")

    exam_id: str = ""
    grades: list[QuestionGrade] = Field(default_factory=list)
    weak_points: list[WeakPoint] = Field(default_factory=list)
    recommendations: list[StudyRecommendation] = Field(default_factory=list)
    raw_total: float = 0.0
    awarded_total: float = 0.0
    percent_score: float = 0.0
    graded_by: dict[str, str] = Field(default_factory=dict, description="question_id -> rule/llm")

    # -- calculations ----------------------------------------------------
    def recompute(self) -> "GradingReport":
        """Recompute totals and the 100-point score from the questions (the model's total is not trusted)."""
        self.raw_total = round(sum(g.full_marks for g in self.grades), 2)
        self.awarded_total = round(sum(g.awarded_marks for g in self.grades), 2)
        self.percent_score = percent_of(self.awarded_total, self.raw_total)
        return self

    def weak_point_names(self) -> list[str]:
        return [w.knowledge_point for w in self.weak_points]


def percent_of(awarded: float, total: float) -> float:
    """Convert to a 100-point scale: awarded / total × 100, rounded to two decimals.

    Returns 0 when total is 0 (avoiding division by zero) and clamps the result to [0, 100].
    """
    if not total or total <= 0:
        return 0.0
    value = (float(awarded) / float(total)) * 100.0
    return round(max(0.0, min(100.0, value)), 2)


def compute_weak_points(
    grades: list[QuestionGrade],
    *,
    chapters: dict[str, str] | None = None,
    threshold: float = 0.6,
) -> list[WeakPoint]:
    """Aggregate score ratios by knowledge point and return those below the threshold (60% by default)."""
    chapters = chapters or {}
    buckets: dict[str, dict[str, Any]] = {}

    for grade in grades:
        point = grade.knowledge_point or "Unlabeled knowledge point"
        bucket = buckets.setdefault(
            point,
            {"total": 0.0, "awarded": 0.0, "ids": []},
        )
        bucket["total"] += grade.full_marks
        bucket["awarded"] += grade.awarded_marks
        bucket["ids"].append(grade.question_id)

    weak: list[WeakPoint] = []
    for point, bucket in buckets.items():
        total = bucket["total"]
        mastery = (bucket["awarded"] / total) if total else 0.0
        if mastery >= threshold:
            continue
        weak.append(
            WeakPoint(
                knowledge_point=point,
                chapter=chapters.get(point),
                total_marks=round(total, 2),
                lost_marks=round(total - bucket["awarded"], 2),
                mastery=round(mastery, 4),
                question_ids=bucket["ids"],
            )
        )

    # Weakest first
    weak.sort(key=lambda w: (w.mastery, -w.lost_marks))
    return weak


__all__ = [
    "GradingReport",
    "GradingStatus",
    "QuestionGrade",
    "StudyRecommendation",
    "WeakPoint",
    "compute_weak_points",
    "percent_of",
]
