"""Agent 3：Grading Teacher（批改老师）。

输入：ExamPublicData + ExamInternalData + user_answers
输出：GradingReport（含百分制总分、薄弱知识点、复习建议）

分工（关键设计）：
  * 选择题 / 判断题 / 填空题 —— 走 services.grading_rules 的确定性规则，
    **不让模型参与打分**，分数完全可复现。
  * 简答题 —— 由模型依据 rubric 打分，但必须返回 awarded_marks 与
    score_basis；没有 rubric 的题会被 Examiner 阶段直接拒绝，到不了这里。
  * 总分一律由代码重算（GradingReport.recompute），不采信模型给的总分。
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
    "严格依据评分规则批改答案，给出可解释的分数："
    "客观题按明确规则判定，简答题按得分点给部分分。"
)
BACKSTORY = (
    "你是阅卷经验丰富的老师，分数给得有依据，"
    "并且能把学生错在哪里讲清楚，从不凭感觉给分。"
)


class GradingTeacher:
    """批改老师。"""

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
        """批改整份试卷。"""
        internal.assert_consistent(public)
        answers = {str(k): str(v) for k, v in (answers or {}).items()}

        grades: list[QuestionGrade] = []
        graded_by: dict[str, str] = {}

        for question in public.questions:
            secret = internal.by_id(question.question_id)
            if secret is None:  # assert_consistent 已保证不会发生
                raise AgentOutputError(f"缺少内部答案：{question.question_id}")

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
            "批改完成：%d 题，得分 %s/%s（%s 分），薄弱点 %d 个",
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
        """批改单题，返回 (成绩, 批改来源)。"""
        # 1) 未作答：任何题型都直接 0 分，不浪费一次模型调用
        if not user_answer:
            return (
                QuestionGrade(
                    question_id=question.question_id,
                    user_answer="",
                    standard_answer=secret.standard_answer,
                    full_marks=question.marks,
                    awarded_marks=0.0,
                    grading_status=GradingStatus.UNANSWERED,
                    explanation=f"未作答。参考答案：{secret.standard_answer}",
                    knowledge_point=question.knowledge_point,
                ),
                "unanswered",
            )

        # 2) 客观题：确定性规则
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
                    score_basis="客观题按标准答案精确匹配",
                ),
                "rule",
            )

        # 3) 简答题：模型 + 评分规则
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
            logger.warning("简答题批改失败，标记为待人工复核：%s", exc)
            return (
                QuestionGrade(
                    question_id=question.question_id,
                    user_answer=user_answer,
                    standard_answer=secret.standard_answer,
                    full_marks=question.marks,
                    awarded_marks=0.0,
                    grading_status=GradingStatus.INCORRECT,
                    explanation=(
                        "自动批改未返回可用结果，本题暂记 0 分，建议人工复核。"
                        f"（原因：{type(exc).__name__}）"
                    ),
                    knowledge_point=question.knowledge_point,
                    score_basis="自动批改失败",
                ),
                "llm_failed",
            )

        if not isinstance(payload, dict):
            raise AgentOutputError("简答题批改输出不是对象")

        awarded = self._clamp_award(payload.get("awarded_marks"), question.marks)
        status = self._normalize_status(payload.get("grading_status"), awarded, question.marks)
        explanation = str(payload.get("explanation") or "").strip() or "（模型未给出解释）"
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
        # 模型没给或给错时，按分数反推
        if awarded >= float(full_marks):
            return GradingStatus.CORRECT
        if awarded > 0:
            return GradingStatus.PARTIAL
        return GradingStatus.INCORRECT


__all__ = ["GOAL", "GradingTeacher", "ROLE"]
