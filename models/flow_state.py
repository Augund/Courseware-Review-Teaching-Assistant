"""Serializable state of the review flow.

This model is the carrier for "progress survives a browser refresh / Cloud restart":
  * After each stage advance, the whole state is serialized into Supabase (review_records.flow_state
    and flow_states.state; the former for business queries, the latter for CrewAI Flow recovery).
  * Recovery reads by owner_id + session_id, verifies ownership, then continues.

Naming aligned with the Phase 3 requirements: owner_id / session_id / file_id / extracted_text /
course_outline / exam_settings / exam_questions / internal_exam_data /
user_answers / grading_results / current_stage.
"""

from __future__ import annotations

from enum import Enum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from models.exam_models import (
    ExamInternalData,
    ExamPublicData,
    ExamQuestionPublic,
    ExamSettings,
)
from models.grading_models import GradingReport, StudyRecommendation
from models.outline_models import CourseOutline


class ReviewStage(str, Enum):
    """Flow stages. Kept in sync with the database CHECK constraint."""

    IDLE = "idle"
    OUTLINE = "outline"
    AWAITING_OUTLINE_CONFIRM = "awaiting_outline_confirm"
    EXAM = "exam"
    AWAITING_ANSWERS = "awaiting_answers"
    GRADING = "grading"
    RECOMMENDATION = "recommendation"
    COMPLETED = "completed"
    FAILED = "failed"


#: Allowed "next step" stage sequence (used to assert the flow never goes backwards)
STAGE_ORDER = [
    ReviewStage.IDLE,
    ReviewStage.OUTLINE,
    ReviewStage.AWAITING_OUTLINE_CONFIRM,
    ReviewStage.EXAM,
    ReviewStage.AWAITING_ANSWERS,
    ReviewStage.GRADING,
    ReviewStage.RECOMMENDATION,
    ReviewStage.COMPLETED,
]


class ReviewFlowState(BaseModel):
    """Complete state snapshot of one review."""

    # CrewAI Flow injects fields such as id into state; allow extra fields here
    model_config = ConfigDict(extra="allow")

    # -- identity and ownership (used for permission checks on recovery) ---
    #    Default empty strings: CrewAI's Flow[T] instantiates State at construction, and if these
    #    were required fields ReviewFlow() would raise ValidationError directly. The real values are
    #    populated from the database in flow.load(), with an explicit non-empty check.
    owner_id: str = ""
    session_id: str = ""
    review_id: str | None = None
    file_id: str | None = None

    # -- courseware ------------------------------------------------------
    extracted_text: str = ""
    source_filename: str | None = None

    # -- stage artifacts -------------------------------------------------
    course_outline: CourseOutline | None = None
    exam_settings: ExamSettings = Field(default_factory=ExamSettings)
    public_exam: ExamPublicData | None = None
    internal_exam_data: ExamInternalData | None = None
    exam_questions: list[ExamQuestionPublic] = Field(default_factory=list)

    user_answers: dict[str, str] = Field(default_factory=dict)
    grading_results: GradingReport | None = None
    recommendations: list[StudyRecommendation] = Field(default_factory=list)

    # -- flow control ----------------------------------------------------
    current_stage: ReviewStage = ReviewStage.IDLE
    attempt_no: int = 1
    outline_confirmed: bool = False
    error: str | None = None

    # -- convenience checks ----------------------------------------------
    @property
    def has_outline(self) -> bool:
        return self.course_outline is not None and not self.course_outline.is_empty()

    @property
    def has_exam(self) -> bool:
        return bool(self.exam_questions) and self.internal_exam_data is not None

    @property
    def is_finished(self) -> bool:
        return self.current_stage in {ReviewStage.COMPLETED, ReviewStage.FAILED}

    def next_action(self) -> str:
        """Hint for the UI/Flow on the next action."""
        if self.error:
            return "failed"
        stage = self.current_stage
        if stage in (ReviewStage.IDLE,):
            return "extract_text"
        if stage is ReviewStage.OUTLINE:
            return "generate_outline"
        if stage is ReviewStage.AWAITING_OUTLINE_CONFIRM:
            return "wait_for_outline_confirm"
        if stage is ReviewStage.EXAM:
            return "generate_exam"
        if stage is ReviewStage.AWAITING_ANSWERS:
            return "wait_for_answers"
        if stage is ReviewStage.GRADING:
            return "grade"
        if stage is ReviewStage.RECOMMENDATION:
            return "recommend"
        return "done"

    def answer_of(self, question_id: str) -> str:
        return (self.user_answers.get(question_id) or "").strip()

    def unanswered_ids(self) -> list[str]:
        return [q.question_id for q in self.exam_questions if not self.answer_of(q.question_id)]

    # -- serialization ---------------------------------------------------
    def to_record_payload(self) -> dict[str, Any]:
        """Map to review_records columns (for Repository writes)."""
        payload: dict[str, Any] = {
            "exam_settings": self.exam_settings.model_dump(mode="json"),
            "public_exam_data": self.public_exam.to_public_dict() if self.public_exam else {},
            "internal_exam_data": (
                self.internal_exam_data.model_dump(mode="json")
                if self.internal_exam_data
                else {}
            ),
            "exam_questions": [q.model_dump(mode="json") for q in self.exam_questions],
            "user_answers": self.user_answers,
            "current_stage": self.current_stage.value,
            "extracted_text": self.extracted_text or None,
            "flow_state": self.model_dump(mode="json"),
        }
        if self.file_id:
            payload["file_id"] = self.file_id
        if self.course_outline is not None:
            payload["course_outline"] = self.course_outline.model_dump(mode="json")
        if self.grading_results is not None:
            report = self.grading_results
            payload["grading_results"] = [g.model_dump(mode="json") for g in report.grades]
            payload["weak_knowledge_points"] = [
                w.model_dump(mode="json") for w in report.weak_points
            ]
            payload["total_score"] = report.percent_score
            payload["percent_score"] = report.percent_score
            # Prefer the recommendations attached to the report (the two agree after recommend())
            payload["recommendations"] = [
                r.model_dump(mode="json") for r in (report.recommendations or self.recommendations)
            ]
            payload["status"] = (
                "completed" if self.current_stage is ReviewStage.COMPLETED else "graded"
            )
        return payload


__all__ = ["ReviewFlowState", "ReviewStage", "STAGE_ORDER"]
