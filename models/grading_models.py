"""批改老师的结构化输出模型。

分数规则：
  * 每题有 marks（满分）与 awarded_marks（得分）。
  * 总分采用百分制：percent_score = 实际得分 / 原始总分 × 100。
  * awarded_marks 永远被 clamp 在 [0, marks] 区间，防止模型给出越界分数。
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
    """单题批改结果。"""

    model_config = ConfigDict(extra="ignore")

    question_id: str
    user_answer: str = ""
    standard_answer: str
    full_marks: float = Field(..., gt=0)
    awarded_marks: float = Field(default=0.0, ge=0)
    grading_status: GradingStatus = GradingStatus.INCORRECT
    explanation: str = ""
    knowledge_point: str | None = None
    #: 部分给分依据（简答题必填，其它可为空）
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
    """薄弱知识点。"""

    model_config = ConfigDict(extra="ignore")

    knowledge_point: str
    chapter: str | None = None
    total_marks: float = 0.0
    lost_marks: float = 0.0
    mastery: float = Field(default=0.0, ge=0, le=1, description="得分率")
    question_ids: list[str] = Field(default_factory=list)

    @property
    def is_weak(self) -> bool:
        return self.mastery < 0.6


class StudyRecommendation(BaseModel):
    """复习建议条目。"""

    model_config = ConfigDict(extra="ignore")

    knowledge_point: str
    advice: str
    priority: int = Field(default=3, ge=1, le=5, description="1 最高")
    related_chapter: str | None = None


class GradingReport(BaseModel):
    """完整批改报告。"""

    model_config = ConfigDict(extra="ignore")

    exam_id: str = ""
    grades: list[QuestionGrade] = Field(default_factory=list)
    weak_points: list[WeakPoint] = Field(default_factory=list)
    recommendations: list[StudyRecommendation] = Field(default_factory=list)
    raw_total: float = 0.0
    awarded_total: float = 0.0
    percent_score: float = 0.0
    graded_by: dict[str, str] = Field(default_factory=dict, description="question_id -> rule/llm")

    # -- 计算 ------------------------------------------------------------
    def recompute(self) -> "GradingReport":
        """按题目重新计算总分与百分制分数（不信任模型给的总分）。"""
        self.raw_total = round(sum(g.full_marks for g in self.grades), 2)
        self.awarded_total = round(sum(g.awarded_marks for g in self.grades), 2)
        self.percent_score = percent_of(self.awarded_total, self.raw_total)
        return self

    def weak_point_names(self) -> list[str]:
        return [w.knowledge_point for w in self.weak_points]


def percent_of(awarded: float, total: float) -> float:
    """百分制换算：awarded / total × 100，保留两位小数。

    total 为 0 时返回 0（避免除零），并保证结果落在 [0, 100]。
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
    """按知识点聚合得分率，返回低于阈值（默认 60%）的薄弱点。"""
    chapters = chapters or {}
    buckets: dict[str, dict[str, Any]] = {}

    for grade in grades:
        point = grade.knowledge_point or "未标注知识点"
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

    # 最薄弱的排前面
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
