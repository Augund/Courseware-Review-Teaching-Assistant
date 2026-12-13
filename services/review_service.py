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
        # 同一份试卷一旦生成就不可变：新测验必须通过 retake() 新建复习记录，
        # 否则会覆盖旧试卷、旧答案与旧批改结果（数据丢失）。
        # 从数据库行恢复的 state 若已有试卷，说明该 review 已经出过题。
        previous_exam = False
        if state.review_id:
            try:
                row = require_review(state.review_id, ctx)
                previous_exam = bool(
                    (row.get("public_exam_data") or {}).get("questions")
                    or row.get("exam_questions")
                )
            except PermissionDeniedError:
                raise
            except Exception as exc:  # noqa: BLE001 - 读不到就当新记录处理
                logger.debug("出题前读取已有试卷失败（忽略）：%s", exc)
        if state.public_exam is not None or state.exam_questions or previous_exam:
            raise StageError(
                "本次复习已经有试卷，不能重新生成覆盖；"
                "如需再练一套，请使用重新出题（会创建新的测验记录，旧记录保留）"
            )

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
        """重新出题：**新建一条复习记录**，旧试卷/答案/成绩原样保留。

        同一份大纲、同一份课件，attempt_no 加一；
        返回的新 state 指向新的 review_id，成为该会话“最近一次测验”。
        """
        return self._start_new_attempt(ctx, state, settings=settings, subset=None)

    def retake_weak(
        self,
        ctx: OwnerContext,
        state: ReviewFlowState,
        *,
        settings: ExamSettings | None = None,
    ) -> ReviewFlowState:
        """只针对薄弱知识点重新出题（错题重练），同样新建复习记录。"""
        report = state.grading_results
        if report is None or not report.weak_points:
            raise StageError("没有薄弱知识点，无法进行错题重练")
        if state.course_outline is None:
            raise StageError("缺少大纲，无法重练")

        weak_names = [w.knowledge_point for w in report.weak_points]
        subset = state.course_outline.subset(weak_names)
        if not subset.all_topics():
            raise StageError("薄弱知识点在大纲里找不到对应内容")

        return self._start_new_attempt(ctx, state, settings=settings, subset=subset)

    def _start_new_attempt(
        self,
        ctx: OwnerContext,
        state: ReviewFlowState,
        *,
        settings: ExamSettings | None,
        subset: CourseOutline | None,
    ) -> ReviewFlowState:
        """在新 review 记录上出题。

        旧 state 只读（不调用 save），因此旧 review_records 行不会被写入任何字段。
        新记录先以 draft 落库，再走 generate_exam 写完整试卷。
        """
        if state.review_id and state.owner_id == ctx.owner_id:
            # 已持久化的旧复习：确认归属后再复制
            require_review(state.review_id, ctx)
        if not state.session_id:
            raise StageError("缺少会话信息，无法重新出题")

        base_outline = state.course_outline if subset is None else subset
        if base_outline is None or not base_outline.all_topics():
            raise StageError("还没有可用的大纲，无法重新出题")

        new_settings = settings or state.exam_settings
        next_attempt = max(1, int(state.attempt_no or 1)) + 1

        record = review_repository.create_review(
            ctx.owner_id,
            session_id=state.session_id,
            file_id=state.file_id,
            current_stage=ReviewStage.IDLE.value,
            status="draft",
            exam_settings=new_settings.model_dump(mode="json"),
            user_answers={},
        )

        fresh = ReviewFlowState(
            owner_id=ctx.owner_id,
            session_id=state.session_id,
            review_id=record["id"],
            file_id=state.file_id,
            extracted_text=state.extracted_text,
            source_filename=state.source_filename,
            course_outline=base_outline,
            exam_settings=new_settings,
            current_stage=ReviewStage.EXAM,
            attempt_no=next_attempt,
            outline_confirmed=True,
        )
        self.save(ctx, fresh)
        logger.info(
            "新建测验：session=%s 旧 review=%s → 新 review=%s attempt=%d",
            state.session_id,
            state.review_id,
            fresh.review_id,
            next_attempt,
        )
        return self.generate_exam(ctx, fresh, settings=new_settings)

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
            # 列里留存了剥离后的薄弱点与建议，恢复时一并拼回，
            # 否则旧记录在成绩页上会看不到薄弱知识点。
            report = GradingReport(
                exam_id=(public_exam.exam_id if public_exam else ""),
                grades=row["grading_results"],
                weak_points=row.get("weak_knowledge_points") or [],
                recommendations=row.get("recommendations") or [],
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
            recommendations=report.recommendations if report else [],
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
    # 历史测验（只读）：重练会新建记录，旧试卷必须能被重新打开
    # ------------------------------------------------------------------
    def list_attempts(self, ctx: OwnerContext, session_id: str) -> list[dict[str, Any]]:
        """列出某会话的历史测验摘要，最新在前。"""
        require_session(session_id, ctx)
        rows = review_repository.list_review_records(
            ctx.owner_id, session_id=session_id, limit=50
        )
        return [review_repository.attempt_summary(row) for row in rows if _has_exam(row)]

    def summarize(self, ctx: OwnerContext, review_id: str) -> dict[str, Any]:
        """单条历史测验的摘要（只读，不推进流程）。"""
        row = require_review(review_id, ctx)
        return review_repository.attempt_summary(row)

    def load_attempt(self, ctx: OwnerContext, review_id: str) -> ReviewFlowState:
        """按 id 以只读方式恢复某次历史测验（用于查看原题与批改结果）。"""
        return self.load(ctx, review_id)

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


def public_exam_snapshot(row: dict[str, Any]) -> dict[str, Any]:
    """从数据库行还原公开试卷快照（只走 ExamPublicData 白名单）。

    优先用 public_exam_data 列；旧记录没有该列时退回 exam_questions 列。
    两者都只含公开字段，因此这里不会把标准答案带出来。
    """
    data = row.get("public_exam_data") or {}
    if data.get("questions"):
        return ExamPublicData.model_validate(data).to_public_dict()

    questions = row.get("exam_questions") or []
    if questions:
        exam = ExamPublicData(
            exam_id=(data.get("exam_id") or ""),
            title=(data.get("title") or "复习测验"),
            total_marks=float(data.get("total_marks") or 0.0),
            questions=questions,
        )
        exam.recompute_total()
        return exam.to_public_dict()

    return {"exam_id": data.get("exam_id"), "title": data.get("title"), "questions": []}


def graded_answers(row: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """把库里的逐题批改结果转成 {question_id: 公开字段}。

    只挑 UI 需要的字段，GradingReport 实例本身不出服务端。
    """
    result: dict[str, dict[str, Any]] = {}
    for grade in row.get("grading_results") or []:
        question_id = grade.get("question_id")
        if not question_id:
            continue
        result[str(question_id)] = {
            "user_answer": grade.get("user_answer") or "",
            "standard_answer": grade.get("standard_answer") or "",
            "full_marks": grade.get("full_marks"),
            "awarded_marks": grade.get("awarded_marks"),
            "grading_status": grade.get("grading_status"),
            "explanation": grade.get("explanation") or "",
            "knowledge_point": grade.get("knowledge_point"),
            "score_basis": grade.get("score_basis"),
        }
    return result


def to_public_report(state: ReviewFlowState) -> dict[str, Any] | None:
    """成绩报告的只读视图（公开试卷快照 + 逐题结果 + 薄弱点 + 建议）。

    没有试卷时返回 None。
    """
    if state.public_exam is None:
        return None
    report = state.grading_results
    weak_points = []
    recommendations = []
    percent_score = None
    awarded_total = None
    raw_total = None
    counts: dict[str, int] = {"correct": 0, "partial": 0, "incorrect": 0, "unanswered": 0}

    if report is not None:
        percent_score = report.percent_score
        awarded_total = report.awarded_total
        raw_total = report.raw_total
        weak_points = [w.model_dump(mode="json") for w in report.weak_points]
        recommendations = [r.model_dump(mode="json") for r in report.recommendations]
        grades = graded_answers(
            {"grading_results": [g.model_dump(mode="json") for g in report.grades]}
        )
        for grade in report.grades:
            key = grade.grading_status.value
            counts[key] = counts.get(key, 0) + 1
    else:
        grades = {}

    return {
        "exam": state.public_exam.to_public_dict(),
        "grades": grades,
        "percent_score": percent_score,
        "awarded_total": awarded_total,
        "raw_total": raw_total,
        "weak_points": weak_points,
        "recommendations": recommendations,
        "counts": counts,
        "attempt_no": state.attempt_no,
    }


def _has_exam(row: dict[str, Any]) -> bool:
    """该复习记录是否已经生成过试卷（用于历史列表过滤）。"""
    return bool(
        ((row.get("public_exam_data") or {}).get("questions"))
        or (row.get("exam_questions") or [])
    )


__all__ = [
    "ReviewService",
    "StageError",
    "graded_answers",
    "public_exam_snapshot",
    "to_public_exam",
    "to_public_report",
]

