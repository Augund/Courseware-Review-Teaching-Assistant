"""出题考官的结构化输出模型。

核心约束（本阶段最关键的安全要求）：
  * ExamPublicData 只含用户可见信息，绝不包含 standard_answer / grading_rubric。
  * ExamInternalData 保存答案与评分规则，只在服务端流转、只落库不返回前端。

两者通过 `ExamInternalData.assert_consistent(public)` 互相校验，防止错配。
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


#: 中文/别名 → 枚举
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
    """用户可配置的出题参数。"""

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
        default=None, description="不指定时按每题 marks 累加"
    )

    @field_validator("question_types", mode="before")
    @classmethod
    def _normalize_types(cls, value: Any) -> Any:
        if value is None:
            # 未指定 → 四种题型都允许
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
    """发给用户看的题目。**不得包含答案**。"""

    model_config = ConfigDict(extra="forbid")  # 多传字段直接报错，防止答案泄漏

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
    """内部题目：带标准答案与评分规则。"""

    model_config = ConfigDict(extra="ignore")

    question_id: str = Field(..., min_length=1)
    standard_answer: str = Field(..., min_length=1)
    grading_rubric: str = Field(..., min_length=1)
    #: 可接受的等价答案（填空/判断用），命中任一即算对
    accepted_answers: list[str] = Field(default_factory=list)
    #: 该题中的得分点，用于简答题部分给分
    scoring_points: list[str] = Field(default_factory=list)

    @field_validator("standard_answer", "grading_rubric", mode="before")
    @classmethod
    def _stringify(cls, value: Any) -> Any:
        if isinstance(value, (list, dict)):
            return str(value)
        return value


class ExamPublicData(BaseModel):
    """公开试卷。"""

    model_config = ConfigDict(extra="ignore")

    exam_id: str
    title: str = "复习测验"
    difficulty: Difficulty = Difficulty.MEDIUM
    total_marks: float = 0.0
    questions: list[ExamQuestionPublic] = Field(default_factory=list)

    def recompute_total(self) -> float:
        self.total_marks = round(sum(q.marks for q in self.questions), 2)
        return self.total_marks

    def question_ids(self) -> list[str]:
        return [q.question_id for q in self.questions]

    def to_public_dict(self) -> dict[str, Any]:
        """明确的白名单导出：只有这里列出的字段能离开服务端。"""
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
    """内部试卷：答案 + 评分规则。"""

    model_config = ConfigDict(extra="ignore")

    exam_id: str
    questions: list[ExamQuestionInternal] = Field(default_factory=list)

    def by_id(self, question_id: str) -> ExamQuestionInternal | None:
        for question in self.questions:
            if question.question_id == question_id:
                return question
        return None

    def assert_consistent(self, public: ExamPublicData) -> None:
        """确保内部试卷与公开试卷是同一套题。"""
        public_ids = set(public.question_ids())
        internal_ids = {q.question_id for q in self.questions}
        if public_ids != internal_ids:
            missing = public_ids - internal_ids
            extra = internal_ids - public_ids
            raise ValueError(
                f"公开试卷与内部试卷不匹配：缺答案 {sorted(missing)}，多余 {sorted(extra)}"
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
