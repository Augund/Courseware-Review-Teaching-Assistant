"""Agent 2: Examiner.

Input: CourseOutline + ExamSettings
Output: (ExamPublicData, ExamInternalData)

Security design (key point of this phase):
  The model returns "question + answer + grading rubric" in one response, but it is immediately
  split locally into two models:
      public   — keeps only the ExamQuestionPublic whitelist fields
      internal — keeps only the answer and grading rubric
  ExamQuestionPublic sets extra="forbid", so even if the model sneaks in a standard_answer
  field, it is rejected here rather than silently reaching the front end.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from typing import Any, Callable

from agents.crewai_runtime import AgentOutputError, build_crew_runner, extract_json
from models.exam_models import (
    Difficulty,
    ExamInternalData,
    ExamPublicData,
    ExamQuestionInternal,
    ExamQuestionPublic,
    ExamSettings,
    QuestionType,
)
from models.outline_models import CourseOutline
from tasks.exam_task import build_exam_prompt

logger = logging.getLogger(__name__)

Runner = Callable[[str, str], str]

ROLE = "Examiner"
GOAL = (
    "Write exam questions from the study outline that cover it broadly, have controlled difficulty, "
    "and can be graded automatically, and give each question a clear standard answer and a usable grading rubric."
)
BACKSTORY = (
    "You are a veteran exam-setting teacher familiar with the design rules for every question type. "
    "Your grading rubrics must let any other teacher arrive at the same score."
)

#: Fields allowed to appear in public questions (whitelist to prevent answer leakage)
PUBLIC_FIELDS = (
    "question_id",
    "question_type",
    "question",
    "options",
    "marks",
    "chapter",
    "knowledge_point",
    "difficulty",
)


@dataclass(frozen=True)
class ExamResult:
    """Exam generation result: public paper + internal paper."""

    public: ExamPublicData
    internal: ExamInternalData

    def public_payload(self) -> dict[str, Any]:
        """Safe data returned to the front end (whitelist export)."""
        return self.public.to_public_dict()


class Examiner:
    """The exam-setting examiner."""

    def __init__(self, runner: Runner | None = None) -> None:
        self._runner = runner

    def _get_runner(self) -> Runner:
        if self._runner is None:
            self._runner = build_crew_runner(role=ROLE, goal=GOAL, backstory=BACKSTORY)
        return self._runner

    # ------------------------------------------------------------------
    def generate(
        self,
        outline: CourseOutline,
        settings: ExamSettings | None = None,
        *,
        strict_count: bool = True,
    ) -> ExamResult:
        """Generate an exam from the outline."""
        settings = settings or ExamSettings()
        # Writing questions requires knowledge points; a flat concept list alone is not enough
        if not outline.all_topics():
            raise AgentOutputError("The outline has no knowledge points; cannot create an exam")

        description, expected = build_exam_prompt(outline, settings)
        raw = self._get_runner()(description, expected)
        payload = extract_json(raw)

        if isinstance(payload, list):
            payload = {"questions": payload}
        if not isinstance(payload, dict):
            raise AgentOutputError(f"Exam output is not an object: {type(payload).__name__}")

        questions = payload.get("questions") or []
        if not isinstance(questions, list) or not questions:
            raise AgentOutputError("Exam output has no questions array")

        if strict_count and len(questions) != settings.question_count:
            raise AgentOutputError(
                f"Wrong number of questions: expected {settings.question_count}, got {len(questions)}"
            )

        exam_id = uuid.uuid4().hex[:12]
        public_questions: list[ExamQuestionPublic] = []
        internal_questions: list[ExamQuestionInternal] = []

        for index, item in enumerate(questions, start=1):
            if not isinstance(item, dict):
                raise AgentOutputError(f"Question {index} is not an object")
            public_item, internal_item = self._split_question(item, index)
            public_questions.append(public_item)
            internal_questions.append(internal_item)

        public = ExamPublicData(
            exam_id=exam_id,
            title=str(payload.get("exam_title") or "Review Quiz"),
            difficulty=settings.difficulty,
            questions=public_questions,
        )
        public.recompute_total()

        internal = ExamInternalData(exam_id=exam_id, questions=internal_questions)
        internal.assert_consistent(public)

        logger.info(
            "Exam generated: exam_id=%s questions=%d total_marks=%s",
            exam_id,
            len(public_questions),
            public.total_marks,
        )
        return ExamResult(public=public, internal=internal)

    # ------------------------------------------------------------------
    def _split_question(
        self,
        item: dict[str, Any],
        index: int,
    ) -> tuple[ExamQuestionPublic, ExamQuestionInternal]:
        """Split a raw question dict into its public and internal parts."""
        question_id = str(item.get("question_id") or f"q{index}").strip() or f"q{index}"

        # 1) Public part: whitelist fields only, not one more
        public_dict = {k: item.get(k) for k in PUBLIC_FIELDS if k in item}
        public_dict["question_id"] = question_id
        public_dict["question_type"] = self._normalize_type(item.get("question_type"))
        public_dict["difficulty"] = self._normalize_difficulty(item.get("difficulty"))

        marks = item.get("marks")
        try:
            public_dict["marks"] = float(marks)
        except (TypeError, ValueError) as exc:
            raise AgentOutputError(f"Question {index} has invalid marks: {marks!r}") from exc
        if public_dict["marks"] <= 0:
            raise AgentOutputError(f"Question {index} marks must be greater than 0")

        # Multiple-choice questions must have options
        options = item.get("options")
        if public_dict["question_type"] == QuestionType.MULTIPLE_CHOICE.value:
            if not isinstance(options, list) or len(options) < 2:
                raise AgentOutputError(f"Question {index} is multiple choice but has no valid options")
            public_dict["options"] = [str(o) for o in options]
        else:
            public_dict["options"] = None

        try:
            public_question = ExamQuestionPublic.model_validate(public_dict)
        except Exception as exc:  # noqa: BLE001
            raise AgentOutputError(f"Question {index} failed public field validation: {exc}") from exc

        # 2) Internal part: answer and grading rubric
        standard_answer = str(item.get("standard_answer") or "").strip()
        rubric = str(item.get("grading_rubric") or "").strip()
        if not standard_answer:
            raise AgentOutputError(f"Question {index} is missing standard_answer")
        if not rubric:
            raise AgentOutputError(f"Question {index} is missing grading_rubric (grading criteria are required)")

        internal_question = ExamQuestionInternal(
            question_id=question_id,
            standard_answer=standard_answer,
            grading_rubric=rubric,
            accepted_answers=[str(a) for a in (item.get("accepted_answers") or []) if str(a).strip()],
            scoring_points=[str(p) for p in (item.get("scoring_points") or []) if str(p).strip()],
        )
        return public_question, internal_question

    # ------------------------------------------------------------------
    @staticmethod
    def _normalize_type(value: Any) -> str:
        if isinstance(value, QuestionType):
            return value.value
        mapping = {
            "single_choice": "multiple_choice",
            "choice": "multiple_choice",
            "选择题": "multiple_choice",
            "judge": "true_false",
            "truefalse": "true_false",
            "判断题": "true_false",
            "fill": "fill_in_blank",
            "填空题": "fill_in_blank",
            "short": "short_answer",
            "简答题": "short_answer",
        }
        text = str(value or "").strip().lower()
        return mapping.get(text, text or "short_answer")

    @staticmethod
    def _normalize_difficulty(value: Any) -> str:
        if isinstance(value, Difficulty):
            return value.value
        mapping = {"简单": "easy", "中等": "medium", "困难": "hard", "难": "hard"}
        text = str(value or "").strip().lower()
        return mapping.get(text, text or "medium")


__all__ = ["ExamResult", "Examiner", "GOAL", "PUBLIC_FIELDS", "ROLE"]
