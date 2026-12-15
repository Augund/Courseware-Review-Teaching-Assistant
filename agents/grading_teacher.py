"""Agent 3: Grading Teacher.

Input: ExamPublicData + ExamInternalData + user_answers
Output: GradingReport (with a 100-point score, weak knowledge points, and study recommendations)

Division of labor (key design):
  * Multiple-choice / true-false / fill-in-the-blank — deterministic rules in services.grading_rules;
    **the model is never involved in scoring**, so scores are fully reproducible.
  * Short-answer — scored by the model against the rubric, but it must return awarded_marks and
    score_basis; questions without a rubric are rejected at the Examiner stage and never reach here.
  * Totals are always recomputed by code (GradingReport.recompute); the model's total is not trusted.
"""

from __future__ import annotations

import logging
from typing import Any, Callable

from agents.crewai_runtime import AgentOutputError, build_crew_runner, extract_json
from models.exam_models import (
    ExamInternalData,
    ExamPublicData,
    ExamQuestionInternal,
    ExamQuestionPublic,
    QuestionType,
)
from models.grading_models import (
    GradingReport,
    GradingStatus,
    QuestionGrade,
    compute_weak_points,
)
from models.outline_models import CourseOutline
from services.grading_rules import grade_objective, is_objective
from services.recommendations import build_recommendations
from tasks.grading_task import build_short_answer_grading_prompt

logger = logging.getLogger(__name__)

Runner = Callable[[str, str], str]

ROLE = "Grading Teacher"
GOAL = (
    "Grade answers strictly against the grading rubric and give explainable scores: "
    "objective questions are decided by explicit rules, and short answers receive partial credit by scoring point."
)
BACKSTORY = (
    "You are an experienced grader whose scores are always justified, "
    "and you can clearly explain where the student went wrong — you never grade by gut feeling."
)


class GradingTeacher:
    """The grading teacher."""

    def __init__(self, runner: Runner | None = None) -> None:
        self._runner = runner

    def _get_runner(self) -> Runner:
        if self._runner is None:
            self._runner = build_crew_runner(role=ROLE, goal=GOAL, backstory=BACKSTORY)
        return self._runner

    # ------------------------------------------------------------------
    def grade(
        self,
        public: ExamPublicData,
        internal: ExamInternalData,
        answers: dict[str, str],
        *,
        outline: CourseOutline | None = None,
        with_recommendations: bool = True,
    ) -> GradingReport:
        """Grade the whole exam."""
        internal.assert_consistent(public)
        answers = {str(k): str(v) for k, v in (answers or {}).items()}

        grades: list[QuestionGrade] = []
        graded_by: dict[str, str] = {}

        for question in public.questions:
            secret = internal.by_id(question.question_id)
            if secret is None:  # assert_consistent guarantees this cannot happen
                raise AgentOutputError(f"Missing internal answer: {question.question_id}")

            user_answer = (answers.get(question.question_id) or "").strip()
            grade, source = self._grade_one(question, secret, user_answer)
            grades.append(grade)
            graded_by[question.question_id] = source

        chapters = {}
        if outline is not None:
            for question in public.questions:
                if question.knowledge_point:
                    chapter = outline.chapter_of(question.knowledge_point)
                    if chapter:
                        chapters[question.knowledge_point] = chapter

        report = GradingReport(
            exam_id=public.exam_id,
            grades=grades,
            graded_by=graded_by,
        )
        report.weak_points = compute_weak_points(grades, chapters=chapters)
        report.recompute()

        if with_recommendations:
            report.recommendations = build_recommendations(report.weak_points, outline)

        logger.info(
            "Grading complete: %d questions, score %s/%s (%s points), %d weak points",
            len(grades),
            report.awarded_total,
            report.raw_total,
            report.percent_score,
            len(report.weak_points),
        )
        return report

    # ------------------------------------------------------------------
    def _grade_one(
        self,
        question: ExamQuestionPublic,
        secret: ExamQuestionInternal,
        user_answer: str,
    ) -> tuple[QuestionGrade, str]:
        """Grade a single question and return (grade, grading source)."""
        # 1) Unanswered: 0 points for every question type; saves a model call
        if not user_answer:
            return (
                QuestionGrade(
                    question_id=question.question_id,
                    user_answer="",
                    standard_answer=secret.standard_answer,
                    full_marks=question.marks,
                    awarded_marks=0.0,
                    grading_status=GradingStatus.UNANSWERED,
                    explanation=f"Unanswered. Reference answer: {secret.standard_answer}",
                    knowledge_point=question.knowledge_point,
                ),
                "unanswered",
            )

        # 2) Objective questions: deterministic rules
        if is_objective(question.question_type):
            result = grade_objective(question, secret, user_answer)
            status = GradingStatus.CORRECT if result.correct else GradingStatus.INCORRECT
            return (
                QuestionGrade(
                    question_id=question.question_id,
                    user_answer=user_answer,
                    standard_answer=secret.standard_answer,
                    full_marks=question.marks,
                    awarded_marks=result.awarded_marks,
                    grading_status=status,
                    explanation=result.explanation,
                    knowledge_point=question.knowledge_point,
                    score_basis="Objective question graded by exact match against the standard answer",
                ),
                "rule",
            )

        # 3) Short answer: model + grading rubric
        return self._grade_short_answer(question, secret, user_answer)

    # ------------------------------------------------------------------
    def _grade_short_answer(
        self,
        question: ExamQuestionPublic,
        secret: ExamQuestionInternal,
        user_answer: str,
    ) -> tuple[QuestionGrade, str]:
        description, expected = build_short_answer_grading_prompt(
            question, secret, user_answer
        )
        try:
            payload = extract_json(self._get_runner()(description, expected))
        except Exception as exc:  # noqa: BLE001
            logger.warning("Short-answer grading failed; marking for manual review: %s", exc)
            return (
                QuestionGrade(
                    question_id=question.question_id,
                    user_answer=user_answer,
                    standard_answer=secret.standard_answer,
                    full_marks=question.marks,
                    awarded_marks=0.0,
                    grading_status=GradingStatus.INCORRECT,
                    explanation=(
                        "Automatic grading returned no usable result. This question is provisionally scored 0; manual review is recommended. "
                        f"(Reason: {type(exc).__name__})"
                    ),
                    knowledge_point=question.knowledge_point,
                    score_basis="Automatic grading failed",
                ),
                "llm_failed",
            )

        if not isinstance(payload, dict):
            raise AgentOutputError("Short-answer grading output is not an object")

        awarded = self._clamp_award(payload.get("awarded_marks"), question.marks)
        status = self._normalize_status(payload.get("grading_status"), awarded, question.marks)
        explanation = str(payload.get("explanation") or "").strip() or "(The model gave no explanation)"
        score_basis = str(payload.get("score_basis") or "").strip() or None

        return (
            QuestionGrade(
                question_id=question.question_id,
                user_answer=user_answer,
                standard_answer=secret.standard_answer,
                full_marks=question.marks,
                awarded_marks=awarded,
                grading_status=status,
                explanation=explanation,
                knowledge_point=question.knowledge_point,
                score_basis=score_basis,
            ),
            "llm",
        )

    # ------------------------------------------------------------------
    @staticmethod
    def _clamp_award(value: Any, full_marks: float) -> float:
        try:
            awarded = float(value)
        except (TypeError, ValueError):
            return 0.0
        return round(max(0.0, min(awarded, float(full_marks))), 2)

    @staticmethod
    def _normalize_status(value: Any, awarded: float, full_marks: float) -> GradingStatus:
        if isinstance(value, GradingStatus):
            return value
        text = str(value or "").strip().lower()
        mapping = {
            "correct": GradingStatus.CORRECT,
            "partial": GradingStatus.PARTIAL,
            "incorrect": GradingStatus.INCORRECT,
            "unanswered": GradingStatus.UNANSWERED,
        }
        if text in mapping:
            return mapping[text]
        # If the model omitted or misspelled it, infer from the score
        if awarded >= float(full_marks):
            return GradingStatus.CORRECT
        if awarded > 0:
            return GradingStatus.PARTIAL
        return GradingStatus.INCORRECT


__all__ = ["GOAL", "GradingTeacher", "ROLE"]
