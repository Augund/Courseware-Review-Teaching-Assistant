"""Agent 2：Examiner（出题考官）。

输入：CourseOutline + ExamSettings
输出：(ExamPublicData, ExamInternalData)

安全设计（本阶段重点）：
  模型一次性返回"题目 + 答案 + 评分规则"，但本地立刻拆成两份模型：
      public  —— 只保留 ExamQuestionPublic 白名单字段
      internal —— 只保留答案与评分规则
  ExamQuestionPublic 设置了 extra="forbid"，模型就算多塞一个
  standard_answer 字段也会被这里拦下，而不是悄悄带到前端。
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
    "依据复习大纲命制覆盖面广、难度可控、可自动批改的测验题，"
    "并为每道题给出明确的标准答案与可执行的评分规则。"
)
BACKSTORY = (
    "你是资深命题教师，熟悉各类题型的设计规范。"
    "你出的评分规则必须让另一位老师看了也能给出同样的分数。"
)

#: 公开题目允许出现的字段（白名单，防止答案泄漏）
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
    """出题结果：公开卷 + 内部卷。"""

    public: ExamPublicData
    internal: ExamInternalData

    def public_payload(self) -> dict[str, Any]:
        """返回给前端的安全数据（白名单导出）。"""
        return self.public.to_public_dict()


class Examiner:
    """出题考官。"""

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
        """根据大纲生成试卷。"""
        settings = settings or ExamSettings()
        # 出题必须要有知识点；只有扁平概念列表不足以支撑命题
        if not outline.all_topics():
            raise AgentOutputError("大纲里没有知识点，无法出题")

        description, expected = build_exam_prompt(outline, settings)
        raw = self._get_runner()(description, expected)
        payload = extract_json(raw)

        if isinstance(payload, list):
            payload = {"questions": payload}
        if not isinstance(payload, dict):
            raise AgentOutputError(f"试卷输出不是对象：{type(payload).__name__}")

        questions = payload.get("questions") or []
        if not isinstance(questions, list) or not questions:
            raise AgentOutputError("试卷输出里没有 questions 数组")

        if strict_count and len(questions) != settings.question_count:
            raise AgentOutputError(
                f"题目数量不符：要求 {settings.question_count} 道，实际 {len(questions)} 道"
            )

        exam_id = uuid.uuid4().hex[:12]
        public_questions: list[ExamQuestionPublic] = []
        internal_questions: list[ExamQuestionInternal] = []

        for index, item in enumerate(questions, start=1):
            if not isinstance(item, dict):
                raise AgentOutputError(f"第 {index} 题不是对象")
            public_item, internal_item = self._split_question(item, index)
            public_questions.append(public_item)
            internal_questions.append(internal_item)

        public = ExamPublicData(
            exam_id=exam_id,
            title=str(payload.get("exam_title") or "复习测验"),
            difficulty=settings.difficulty,
            questions=public_questions,
        )
        public.recompute_total()

        internal = ExamInternalData(exam_id=exam_id, questions=internal_questions)
        internal.assert_consistent(public)

        logger.info(
            "出题完成：exam_id=%s 题数=%d 总分=%s",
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
        """把一道题的原始字典拆成公开部分与内部部分。"""
        question_id = str(item.get("question_id") or f"q{index}").strip() or f"q{index}"

        # 1) 公开部分：只取白名单字段，多一个都不行
        public_dict = {k: item.get(k) for k in PUBLIC_FIELDS if k in item}
        public_dict["question_id"] = question_id
        public_dict["question_type"] = self._normalize_type(item.get("question_type"))
        public_dict["difficulty"] = self._normalize_difficulty(item.get("difficulty"))

        marks = item.get("marks")
        try:
            public_dict["marks"] = float(marks)
        except (TypeError, ValueError) as exc:
            raise AgentOutputError(f"第 {index} 题 marks 非法：{marks!r}") from exc
        if public_dict["marks"] <= 0:
            raise AgentOutputError(f"第 {index} 题 marks 必须大于 0")

        # 选择题必须有选项
        options = item.get("options")
        if public_dict["question_type"] == QuestionType.MULTIPLE_CHOICE.value:
            if not isinstance(options, list) or len(options) < 2:
                raise AgentOutputError(f"第 {index} 题是选择题但没有有效 options")
            public_dict["options"] = [str(o) for o in options]
        else:
            public_dict["options"] = None

        try:
            public_question = ExamQuestionPublic.model_validate(public_dict)
        except Exception as exc:  # noqa: BLE001
            raise AgentOutputError(f"第 {index} 题公开字段校验失败：{exc}") from exc

        # 2) 内部部分：答案与评分规则
        standard_answer = str(item.get("standard_answer") or "").strip()
        rubric = str(item.get("grading_rubric") or "").strip()
        if not standard_answer:
            raise AgentOutputError(f"第 {index} 题缺少 standard_answer")
        if not rubric:
            raise AgentOutputError(f"第 {index} 题缺少 grading_rubric（不允许无评分标准）")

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
