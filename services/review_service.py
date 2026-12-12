"""复习流程编排服务（与 LLM 无关）。

职责边界：
  * 负责 Stage 推进、状态持久化、权限校验、资源归属校验。
  * **不负责**提示词与模型调用——那些在 agents/ 里，通过构造参数注入，
    因此测试可以塞入假 Agent，零 API 调用、完全确定。
  * Agent 不直接碰数据库：本服务是唯一的数据访问入口。

持久化策略（满足"不能只靠内存/session_state"）：
  * 每次推进都把完整 ReviewFlowState 写入 review_records.flow_state。
  * 恢复时优先读 flow_state（无损），读不到再用各列拼装（兼容旧记录）。
"""

from __future__ import annotations

import logging
from typing import Any

from auth.guards import require_file, require_review, require_session
from auth.models import OwnerContext, PermissionDeniedError
from database import file_repository, review_repository
from database.supabase_client import ValidationError
from models.exam_models import ExamInternalData, ExamPublicData, ExamSettings
from models.flow_state import ReviewFlowState, ReviewStage
from models.grading_models import GradingReport
from models.outline_models import CourseOutline
from services.recommendations import build_recommendations
from services.text_extraction import extract_text

logger = logging.getLogger(__name__)


class StageError(RuntimeError):
    """当前阶段不允许该操作。"""


class ReviewService:
    """复习流程的唯编排入口。"""

    def __init__(
        self,
        *,
        outline_teacher: Any | None = None,
        examiner: Any | None = None,
        grader: Any | None = None,
        storage: Any | None = None,
    ) -> None:
        self._outline_teacher = outline_teacher
        self._examiner = examiner
        self._grader = grader
        self._storage = storage

    # ------------------------------------------------------------------
    # 惰性构造 Agent（只在实际调用时导入 crewai / 读取密钥）
    # ------------------------------------------------------------------
    @property
    def outline_teacher(self) -> Any:
        if self._outline_teacher is None:
            from agents.outline_teacher import OutlineTeacher

            self._outline_teacher = OutlineTeacher()
        return self._outline_teacher

    @property
    def examiner(self) -> Any:
        if self._examiner is None:
            from agents.examiner import Examiner

            self._examiner = Examiner()
        return self._examiner

    @property
    def grader(self) -> Any:
        if self._grader is None:
            from agents.grading_teacher import GradingTeacher

            self._grader = GradingTeacher()
        return self._grader

    @property
    def storage(self) -> Any:
        if self._storage is None:
            from storage.file_storage import get_storage

            self._storage = get_storage()
        return self._storage

    # ==================================================================
    # Stage 0：创建一次复习
    # ==================================================================
    def start(
        self,
        ctx: OwnerContext,
        session_id: str,
        *,
        exam_settings: ExamSettings | None = None,
    ) -> ReviewFlowState:
        """在某个会话下开启一次复习（新建 review 记录）。"""
        session = require_session(session_id, ctx)
        settings = exam_settings or ExamSettings()

        record = review_repository.create_review(
            ctx.owner_id,
            session_id=session["id"],
            current_stage=ReviewStage.IDLE.value,
            status="draft",
            exam_settings=settings.model_dump(mode="json"),
            user_answers={},
        )

        state = ReviewFlowState(
            owner_id=ctx.owner_id,
            session_id=session["id"],
            review_id=record["id"],
            exam_settings=settings,
            current_stage=ReviewStage.IDLE,
        )
        self.save(ctx, state)
        logger.info("复习已创建：review_id=%s session=%s", record["id"], session["id"])
        return state

    # ==================================================================
    # Stage 1：读取课件
    # ==================================================================
    def attach_file(
        self,
        ctx: OwnerContext,
        state: ReviewFlowState,
        file_id: str,
    ) -> ReviewFlowState:
        """把课件挂到本次复习上并抽取文本（优先复用已解析结果）。"""
        file_row = require_file(file_id, ctx)

        text = (file_row.get("extracted_text") or "").strip()
        if text:
            logger.info("复用已解析文本：file_id=%s 长度=%d", file_id, len(text))
        else:
            data = self.storage.download_file(file_row["storage_path"])
            text = extract_text(file_row["original_filename"], data)
            if not text.strip():
                raise ValidationError(
                    "课件没有可提取的文本（可能是扫描版 PDF），请换一份文件"
                )
            file_repository.save_extracted_text(ctx.owner_id, file_id, text)
            logger.info("已抽取文本：file_id=%s 长度=%d", file_id, len(text))

        state.file_id = file_id
        state.source_filename = file_row.get("original_filename")
        state.extracted_text = text
        state.current_stage = ReviewStage.OUTLINE
        state.error = None
        return self.save(ctx, state)

    # ==================================================================
    # Stage 2：生成大纲
    # ==================================================================
    def generate_outline(self, ctx: OwnerContext, state: ReviewFlowState) -> ReviewFlowState:
        self._require_stage(state, ReviewStage.OUTLINE)
        if not state.extracted_text.strip():
            raise StageError("还没有课件文本，请先 attach_file()")

        outline: CourseOutline = self.outline_teacher.generate(
            state.extracted_text,
            course_hint=state.source_filename,
        )
        state.course_outline = outline
        state.current_stage = ReviewStage.AWAITING_OUTLINE_CONFIRM
        state.outline_confirmed = False
        state.error = None
        return self.save(ctx, state)

    def confirm_outline(
        self,
        ctx: OwnerContext,
        state: ReviewFlowState,
        *,
        confirmed: bool = True,
    ) -> ReviewFlowState:
        """等待用户确认大纲。确认后进入出题阶段。"""
        self._require_stage(state, ReviewStage.AWAITING_OUTLINE_CONFIRM)
        state.outline_confirmed = bool(confirmed)
        if confirmed:
            state.current_stage = ReviewStage.EXAM
        return self.save(ctx, state)

    # ==================================================================
    # Stage 3：出题
    # ==================================================================
    def generate_exam(
        self,
        ctx: OwnerContext,
        state: ReviewFlowState,
        *,
        settings: ExamSettings | None = None,
    ) -> ReviewFlowState:
        if state.current_stage not in (ReviewStage.EXAM, ReviewStage.AWAITING_OUTLINE_CONFIRM):
            raise StageError(
                f"当前阶段 {state.current_stage.value} 不能出题，"
                "需要先确认大纲（confirm_outline）"
            )
        if state.course_outline is None:
            raise StageError("还没有大纲，无法出题")

        if settings is not None:
            state.exam_settings = settings

        result = self.examiner.generate(state.course_outline, state.exam_settings)
        public: ExamPublicData = result.public
        internal: ExamInternalData = result.internal
        internal.assert_consistent(public)

        state.public_exam = public
        state.internal_exam_data = internal
        state.exam_questions = list(public.questions)
        state.current_stage = ReviewStage.AWAITING_ANSWERS
        state.user_answers = {}
        state.grading_results = None
        state.error = None
        return self.save(ctx, state)

    # ==================================================================
    # Stage 4：提交答案
    # ==================================================================
    def submit_answers(
        self,
        ctx: OwnerContext,
        state: ReviewFlowState,
        answers: dict[str, str],
    ) -> ReviewFlowState:
        self._require_stage(state, ReviewStage.AWAITING_ANSWERS)
        if not state.has_exam:
            raise StageError("还没有试卷，无法提交答案")

        valid_ids = {q.question_id for q in state.exam_questions}
        unknown = set(answers) - valid_ids
        if unknown:
            raise ValidationError(f"提交了不存在的题目：{sorted(unknown)}")

        cleaned = {str(k): str(v).strip() for k, v in answers.items()}
        state.user_answers.update(cleaned)
        state.current_stage = ReviewStage.GRADING
        state.error = None
        return self.save(ctx, state)

    # ==================================================================
    # Stage 5：批改
    # ==================================================================
    def grade(self, ctx: OwnerContext, state: ReviewFlowState) -> ReviewFlowState:
        self._require_stage(state, ReviewStage.GRADING)
        if state.public_exam is None or state.internal_exam_data is None:
            raise StageError("缺少试卷数据，无法批改")

        report: GradingReport = self.grader.grade(
            state.public_exam,
            state.internal_exam_data,
            state.user_answers,
            outline=state.course_outline,
        )
        # 再算一遍，确保百分制来自代码而不是模型
        report.recompute()

        state.grading_results = report
        state.recommendations = report.recommendations
        state.current_stage = ReviewStage.RECOMMENDATION
        state.error = None
        return self.save(ctx, state)

    # ==================================================================
    # Stage 6：复习建议
    # ==================================================================
    def recommend(self, ctx: OwnerContext, state: ReviewFlowState) -> ReviewFlowState:
        self._require_stage(state, ReviewStage.RECOMMENDATION)
        report = state.grading_results
        if report is None:
            raise StageError("还没有批改结果，无法生成建议")

        if not state.recommendations:
            state.recommendations = build_recommendations(
                report.weak_points, state.course_outline
            )
        state.current_stage = ReviewStage.COMPLETED
        state.error = None
        return self.save(ctx, state)

    def retake(
        self,
        ctx: OwnerContext,
        state: ReviewFlowState,
        *,
        settings: ExamSettings | None = None,
    ) -> ReviewFlowState:
        """重新出题（同一份大纲，新试卷）。

        会清空上一次的作答与批改结果，但保留大纲与课件文本。
        """
        if state.course_outline is None or not state.course_outline.all_topics():
            raise StageError("还没有可用的大纲，无法重新出题")
        state.current_stage = ReviewStage.EXAM
        state.outline_confirmed = True
        return self.generate_exam(ctx, state, settings=settings)

    def retake_weak(
        self,
        ctx: OwnerContext,
        state: ReviewFlowState,
        *,
        settings: ExamSettings | None = None,
    ) -> ReviewFlowState:
        """只针对薄弱知识点重新出题（错题重练）。"""
        report = state.grading_results
        if report is None or not report.weak_points:
            raise StageError("没有薄弱知识点，无法进行错题重练")
        if state.course_outline is None:
            raise StageError("缺少大纲，无法重练")

        weak_names = [w.knowledge_point for w in report.weak_points]
        subset = state.course_outline.subset(weak_names)
        if not subset.all_topics():
            raise StageError("薄弱知识点在大纲里找不到对应内容")

        # 临时用子大纲出题，出完恢复完整大纲，避免丢失其它知识点
        original = state.course_outline
        try:
            state.course_outline = subset
            state.current_stage = ReviewStage.EXAM
            state.outline_confirmed = True
            state = self.generate_exam(ctx, state, settings=settings)
        finally:
            state.course_outline = original
            self.save(ctx, state)
        return state

    # ==================================================================
    # 持久化与恢复
    # ==================================================================
    def save(self, ctx: OwnerContext, state: ReviewFlowState) -> ReviewFlowState:
        """把状态整体写回 Supabase。"""
        if not state.review_id:
            raise StageError("state 缺少 review_id，无法保存")
        if state.owner_id != ctx.owner_id:
            raise PermissionDeniedError("state.owner_id 与当前设备身份不一致")

        payload = state.to_record_payload()
        review_repository.update_review_record(ctx.owner_id, state.review_id, **payload)
        return state

    def load(self, ctx: OwnerContext, review_id: str) -> ReviewFlowState:
        """从数据库恢复状态（优先 flow_state 快照）。"""
        row = require_review(review_id, ctx)
        if row["owner_id"] != ctx.owner_id:
            raise PermissionDeniedError("复习记录不属于当前 Owner")

        snapshot = row.get("flow_state") or {}
        if snapshot:
            try:
                state = ReviewFlowState.model_validate(snapshot)
                if state.owner_id != ctx.owner_id:
                    raise PermissionDeniedError("快照归属异常，拒绝加载")
                # 数据库里的阶段是最新的事实来源
                if row.get("current_stage"):
                    state.current_stage = ReviewStage(row["current_stage"])
                state.review_id = row["id"]
                return state
            except PermissionDeniedError:
                raise
            except Exception as exc:  # noqa: BLE001 - 快照损坏则回退到列拼装
                logger.warning("flow_state 快照损坏，改用列重建：%s", exc)

        return self._rebuild_from_row(ctx, row)

    def _rebuild_from_row(self, ctx: OwnerContext, row: dict[str, Any]) -> ReviewFlowState:
        """兼容旧记录：没有 flow_state 时用各列拼装。"""
        outline = None
        if row.get("course_outline"):
            outline = CourseOutline.model_validate(row["course_outline"])

        public_exam = None
        if row.get("public_exam_data"):
            public_exam = ExamPublicData.model_validate(row["public_exam_data"])

        internal = None
        if row.get("internal_exam_data"):
            internal = ExamInternalData.model_validate(row["internal_exam_data"])

        report = None
        if row.get("grading_results"):
            report = GradingReport(
                exam_id=(public_exam.exam_id if public_exam else ""),
                grades=row["grading_results"],
            ).recompute()

        state = ReviewFlowState(
            owner_id=ctx.owner_id,
            session_id=row.get("session_id") or "",
            review_id=row["id"],
            file_id=str(row["file_id"]) if row.get("file_id") else None,
            extracted_text=row.get("extracted_text") or "",
            course_outline=outline,
            exam_settings=ExamSettings.model_validate(row.get("exam_settings") or {}),
            public_exam=public_exam,
            internal_exam_data=internal,
            exam_questions=[q for q in (public_exam.questions if public_exam else [])],
            user_answers=row.get("user_answers") or {},
            grading_results=report,
            current_stage=ReviewStage(row.get("current_stage") or "idle"),
        )
        return state

    def resume(self, ctx: OwnerContext, review_id: str) -> dict[str, Any]:
        """恢复未完成的复习，返回下一步动作提示。"""
        state = self.load(ctx, review_id)
        action = state.next_action()
        logger.info("恢复复习：review_id=%s 阶段=%s 下一步=%s", review_id, state.current_stage.value, action)
        return {
            "state": state,
            "review_id": review_id,
            "current_stage": state.current_stage.value,
            "next_action": action,
            "question_count": len(state.exam_questions),
            "answered_count": len(state.user_answers),
        }

    def find_latest_for_session(
        self, ctx: OwnerContext, session_id: str
    ) -> ReviewFlowState | None:
        """取该会话最近一次复习（用于刷新后自动续上）。"""
        require_session(session_id, ctx)
        row = review_repository.get_review_record(ctx.owner_id, session_id=session_id)
        if row is None:
            return None
        return self.load(ctx, row["id"])

    # ------------------------------------------------------------------
    @staticmethod
    def _require_stage(state: ReviewFlowState, expected: ReviewStage) -> None:
        if state.current_stage is not expected:
            raise StageError(
                f"当前阶段是 {state.current_stage.value}，"
                f"该操作只能在 {expected.value} 阶段执行"
            )


def to_public_exam(state: ReviewFlowState) -> dict[str, Any]:
    """把试卷的安全部分导出给前端（白名单，绝不带答案）。"""
    if state.public_exam is None:
        return {"exam_id": None, "questions": []}
    return state.public_exam.to_public_dict()


__all__ = ["ReviewService", "StageError", "to_public_exam"]
