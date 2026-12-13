"""复习流程的可序列化状态。

这个模型是"浏览器刷新 / Cloud 重启不丢进度"的载体：
  * 每次 Stage 推进后，整体序列化写入 Supabase（review_records.flow_state
    与 flow_states.state 两处，前者供业务查询，后者供 CrewAI Flow 恢复）。
  * 恢复时按 owner_id + session_id 读取，校验归属后再继续。

命名对齐第三阶段需求：owner_id / session_id / file_id / extracted_text /
course_outline / exam_settings / exam_questions / internal_exam_data /
user_answers / grading_results / current_stage。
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
    """流程阶段。与数据库 CHECK 约束保持一致。"""

    IDLE = "idle"
    OUTLINE = "outline"
    AWAITING_OUTLINE_CONFIRM = "awaiting_outline_confirm"
    EXAM = "exam"
    AWAITING_ANSWERS = "awaiting_answers"
    GRADING = "grading"
    RECOMMENDATION = "recommendation"
    COMPLETED = "completed"
    FAILED = "failed"


#: 允许"下一步"的阶段序列（用于断言流程不回退）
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
    """一次复习的完整状态快照。"""

    # CrewAI Flow 会给 state 注入 id 等字段，这里允许额外字段
    model_config = ConfigDict(extra="allow")

    # -- 身份与归属（恢复时用于权限校验）--------------------------------
    #    默认空串：CrewAI 的 Flow[T] 会在构造时实例化 State，若这里是必填字段，
    #    ReviewFlow() 会直接抛 ValidationError。真正的值在 flow.load() 里从
    #    数据库填充，并会显式校验非空。
    owner_id: str = ""
    session_id: str = ""
    review_id: str | None = None
    file_id: str | None = None

    # -- 课件 ------------------------------------------------------------
    extracted_text: str = ""
    source_filename: str | None = None

    # -- 阶段产物 --------------------------------------------------------
    course_outline: CourseOutline | None = None
    exam_settings: ExamSettings = Field(default_factory=ExamSettings)
    public_exam: ExamPublicData | None = None
    internal_exam_data: ExamInternalData | None = None
    exam_questions: list[ExamQuestionPublic] = Field(default_factory=list)

    user_answers: dict[str, str] = Field(default_factory=dict)
    grading_results: GradingReport | None = None
    recommendations: list[StudyRecommendation] = Field(default_factory=list)

    # -- 流程控制 --------------------------------------------------------
    current_stage: ReviewStage = ReviewStage.IDLE
    attempt_no: int = 1
    outline_confirmed: bool = False
    error: str | None = None

    # -- 便捷判定 --------------------------------------------------------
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
        """给 UI/Flow 的下一步提示。"""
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

    # -- 序列化 ----------------------------------------------------------
    def to_record_payload(self) -> dict[str, Any]:
        """映射到 review_records 的列（供 Repository 写入）。"""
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
            # 以 report 上的建议为准（recommend() 之后两者一致）
            payload["recommendations"] = [
                r.model_dump(mode="json") for r in (report.recommendations or self.recommendations)
            ]
            payload["status"] = (
                "completed" if self.current_stage is ReviewStage.COMPLETED else "graded"
            )
        return payload


__all__ = ["ReviewFlowState", "ReviewStage", "STAGE_ORDER"]
