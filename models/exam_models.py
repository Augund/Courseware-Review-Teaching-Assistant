"""Structured output models for the Examiner.

Core constraints (the most critical security requirement of this phase):
  * ExamPublicData contains only user-visible information; it never includes standard_answer / grading_rubric.
  * ExamInternalData stores answers and grading rubrics; it flows only server-side and is persisted but never returned to the front end.

The two are cross-validated via `ExamInternalData.assert_consistent(public)` to prevent mismatches.
"""

from __future__ import annotations

from enum import Enum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator


class QuestionType(str, Enum):
    MULTIPLE_CHOICE = "multiple_choice"
    TRUE_FALSE = "true_false"
    FILL_IN_BLANK = "fill_in_blank"
    SHORT_ANSWER = "short_answer"


class Difficulty(str, Enum):
    EASY = "easy"
    MEDIUM = "medium"
    HARD = "hard"


#: Aliases (including Chinese) -> enum
_QUESTION_TYPE_ALIASES = {
    "single_choice": QuestionType.MULTIPLE_CHOICE,
    "choice": QuestionType.MULTIPLE_CHOICE,
    "mcq": QuestionType.MULTIPLE_CHOICE,
    "选择题": QuestionType.MULTIPLE_CHOICE,
    "单选": QuestionType.MULTIPLE_CHOICE,
    "true/false": QuestionType.TRUE_FALSE,
    "truefalse": QuestionType.TRUE_FALSE,
    "judge": QuestionType.TRUE_FALSE,
    "判断题": QuestionType.TRUE_FALSE,
    "fill_in_blanks": QuestionType.FILL_IN_BLANK,
    "fill": QuestionType.FILL_IN_BLANK,
    "blank": QuestionType.FILL_IN_BLANK,
    "填空题": QuestionType.FILL_IN_BLANK,
    "short": QuestionType.SHORT_ANSWER,
    "简答题": QuestionType.SHORT_ANSWER,
    "问答": QuestionType.SHORT_ANSWER,
}


class ExamSettings(BaseModel):
    """User-configurable exam parameters."""

    model_config = ConfigDict(extra="ignore")

    question_count: int = Field(default=5, ge=1, le=30)
    question_types: list[QuestionType] = Field(
        default_factory=lambda: [
            QuestionType.MULTIPLE_CHOICE,
            QuestionType.TRUE_FALSE,
            QuestionType.FILL_IN_BLANK,
            QuestionType.SHORT_ANSWER,
        ]
    )
    difficulty: Difficulty = Difficulty.MEDIUM
    total_marks: int | None = Field(
        default=None, description="When not specified, sums the marks of each question"
    )

    @field_validator("question_types", mode="before")
    @classmethod
    def _normalize_types(cls, value: Any) -> Any:
        if value is None:
            # Not specified → all four question types are allowed
            return [
                QuestionType.MULTIPLE_CHOICE,
                QuestionType.TRUE_FALSE,
                QuestionType.FILL_IN_BLANK,
                QuestionType.SHORT_ANSWER,
            ]
        if isinstance(value, (str, QuestionType)):
            value = [value]
        result = []
        for item in value:
            if isinstance(item, QuestionType):
                result.append(item)
                continue
            key = str(item).strip().lower()
            if key in _QUESTION_TYPE_ALIASES:
                result.append(_QUESTION_TYPE_ALIASES[key])
            else:
                result.append(item)
        return result or [
            QuestionType.MULTIPLE_CHOICE,
            QuestionType.TRUE_FALSE,
            QuestionType.FILL_IN_BLANK,
            QuestionType.SHORT_ANSWER,
        ]


class ExamQuestionPublic(BaseModel):
    """A question shown to the user. **Must not contain the answer**."""

    model_config = ConfigDict(extra="forbid")  # Any extra field errors out, preventing answer leakage

    question_id: str = Field(..., min_length=1)
    question_type: QuestionType
    question: str = Field(..., min_length=1)
    options: list[str] | None = None
    marks: float = Field(..., gt=0)
    chapter: str | None = None
    knowledge_point: str | None = None
    difficulty: Difficulty = Difficulty.MEDIUM

    @field_validator("question_type", mode="before")
    @classmethod
    def _normalize_type(cls, value: Any) -> Any:
        if isinstance(value, QuestionType):
            return value
        return _QUESTION_TYPE_ALIASES.get(str(value).strip().lower(), value)


class ExamQuestionInternal(BaseModel):
    """Internal question: includes the standard answer and grading rubric."""

    model_config = ConfigDict(extra="ignore")

    question_id: str = Field(..., min_length=1)
    standard_answer: str = Field(..., min_length=1)
    grading_rubric: str = Field(..., min_length=1)
    #: Acceptable equivalent answers (for fill-in/true-false); matching any one counts as correct
    accepted_answers: list[str] = Field(default_factory=list)
    #: Scoring points for this question, used for short-answer partial credit
    scoring_points: list[str] = Field(default_factory=list)

    @field_validator("standard_answer", "grading_rubric", mode="before")
    @classmethod
    def _stringify(cls, value: Any) -> Any:
        if isinstance(value, (list, dict)):
            return str(value)
        return value


class ExamPublicData(BaseModel):
    """Public exam paper."""

    model_config = ConfigDict(extra="ignore")

    exam_id: str
    title: str = "Review Quiz"
    difficulty: Difficulty = Difficulty.MEDIUM
    total_marks: float = 0.0
    questions: list[ExamQuestionPublic] = Field(default_factory=list)

    def recompute_total(self) -> float:
        self.total_marks = round(sum(q.marks for q in self.questions), 2)
        return self.total_marks

    def question_ids(self) -> list[str]:
        return [q.question_id for q in self.questions]

    def to_public_dict(self) -> dict[str, Any]:
        """Explicit whitelist export: only the fields listed here may leave the server."""
        return {
            "exam_id": self.exam_id,
            "title": self.title,
            "difficulty": self.difficulty.value,
            "total_marks": self.total_marks,
            "questions": [
                {
                    "question_id": q.question_id,
                    "question_type": q.question_type.value,
                    "question": q.question,
                    "options": q.options,
                    "marks": q.marks,
                    "chapter": q.chapter,
                    "knowledge_point": q.knowledge_point,
                    "difficulty": q.difficulty.value,
                }
                for q in self.questions
            ],
        }


class ExamInternalData(BaseModel):
    """Internal exam paper: answers + grading rubrics."""

    model_config = ConfigDict(extra="ignore")

    exam_id: str
    questions: list[ExamQuestionInternal] = Field(default_factory=list)

    def by_id(self, question_id: str) -> ExamQuestionInternal | None:
        for question in self.questions:
            if question.question_id == question_id:
                return question
        return None

    def assert_consistent(self, public: ExamPublicData) -> None:
        """Ensure the internal and public papers are the same set of questions."""
        public_ids = set(public.question_ids())
        internal_ids = {q.question_id for q in self.questions}
        if public_ids != internal_ids:
            missing = public_ids - internal_ids
            extra = internal_ids - public_ids
            raise ValueError(
                f"Public and internal papers do not match: missing answers {sorted(missing)}, extra {sorted(extra)}"
            )


__all__ = [
    "Difficulty",
    "ExamInternalData",
    "ExamPublicData",
    "ExamQuestionInternal",
    "ExamQuestionPublic",
    "ExamSettings",
    "QuestionType",
]
