"""第三阶段 · 完整流程测试（真实 Supabase，假 LLM）。

运行：python -m tests.test_review_flow

覆盖：
  测试 2  大纲能保存到 Supabase
  测试 4  题目能保存到数据库
  测试 5  标准答案不出现在公开数据中
  测试 6  用户答案能保存
  测试 12 完整批改结果能保存
"""

from __future__ import annotations

import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from auth import device_auth, owner_manager  # noqa: E402
from auth.models import OwnerContext  # noqa: E402
from database import chat_repository, file_repository, review_repository  # noqa: E402
from database.supabase_client import get_supabase_client  # noqa: E402
from models.flow_state import ReviewStage  # noqa: E402
from services.review_service import ReviewService, StageError, to_public_exam  # noqa: E402
from storage.file_storage import get_storage  # noqa: E402
from tests.fakes import SAMPLE_ANSWERS, SAMPLE_TEXT, make_service  # noqa: E402
from tests.harness import Harness, cleanup_owner, require_stage3_schema  # noqa: E402

DEMO_FILENAME = "demo-course.md"


def main() -> int:
    h = Harness("第三阶段 · 完整流程（数据库）")
    if not require_stage3_schema():
        return 2

    ctx: OwnerContext | None = None
    owner_id = ""
    uploaded_path: str | None = None

    try:
        # ------------------------------------------------------------------
        h.section("[准备] 身份、会话、课件上传")
        ctx, owner_id = h.check("创建测试 Owner 与设备", _make_ctx)
        if ctx is None:
            return h.summary()

        session = h.check(
            "创建复习会话",
            lambda: chat_repository.create_session(owner_id, title="[TEST] 第三阶段流程"),
        )
        if session is None:
            return h.summary()

        storage = get_storage()
        upload = h.check(
            "上传示例课件到私有桶",
            lambda: storage.upload_file(
                owner_id=owner_id,
                session_id=session["id"],
                filename=DEMO_FILENAME,
                data=SAMPLE_TEXT.encode("utf-8"),
            ),
        )
        if upload is None:
            return h.summary()
        uploaded_path = upload["storage_path"]

        file_row = h.check(
            "写入课件元数据",
            lambda: file_repository.create_file_record(
                owner_id,
                upload["original_filename"],
                upload["storage_path"],
                upload["file_type"],
                upload["file_size"],
                session_id=session["id"],
            ),
        )
        if file_row is None:
            return h.summary()

        service = make_service()

        # ------------------------------------------------------------------
        h.section("[Stage 0] 创建复习")
        state = h.check("start() 创建复习记录", lambda: service.start(ctx, session["id"]))
        if state is None:
            return h.summary()
        h.assert_that("初始阶段为 idle", lambda: _eq(state.current_stage, ReviewStage.IDLE))
        h.assert_that("review_id 已生成", lambda: _truthy(state.review_id))

        # ------------------------------------------------------------------
        h.section("[Stage 1] 读取课件")
        state = h.check(
            "attach_file() 从 Storage 下载并抽取文本",
            lambda: service.attach_file(ctx, state, file_row["id"]),
        )
        if state is None:
            return h.summary()
        h.assert_that("文本已抽取", lambda: _gt(len(state.extracted_text), 50))
        h.assert_that("阶段推进到 outline", lambda: _eq(state.current_stage, ReviewStage.OUTLINE))

        db_file = file_repository.get_file_metadata(file_row["id"], owner_id)
        h.assert_that(
            "抽取文本已回写到 uploaded_files.extracted_text",
            lambda: _gt(len((db_file or {}).get("extracted_text") or ""), 50),
        )

        # ------------------------------------------------------------------
        h.section("[Stage 2] 生成并保存大纲（测试 2）")
        h.expect(
            "阶段不对时拒绝出题",
            lambda: service.generate_exam(ctx, state),
            StageError,
        )

        state = h.check("generate_outline() 生成大纲", lambda: service.generate_outline(ctx, state))
        if state is None:
            return h.summary()
        h.assert_that(
            "阶段进入等待确认",
            lambda: _eq(state.current_stage, ReviewStage.AWAITING_OUTLINE_CONFIRM),
        )

        row = review_repository.get_review_record(owner_id, review_id=state.review_id)
        h.assert_that(
            "大纲已写入数据库",
            lambda: _gt(len((row or {}).get("course_outline") or {}), 0),
        )
        h.assert_that(
            "数据库阶段字段同步",
            lambda: _eq((row or {}).get("current_stage"), "awaiting_outline_confirm"),
        )

        state = h.check(
            "confirm_outline() 确认大纲",
            lambda: service.confirm_outline(ctx, state, confirmed=True),
        )
        if state is None:
            return h.summary()
        h.assert_that("阶段进入 exam", lambda: _eq(state.current_stage, ReviewStage.EXAM))

        # ------------------------------------------------------------------
        h.section("[Stage 3] 出题并保存（测试 4/5）")
        state = h.check("generate_exam() 生成试卷", lambda: service.generate_exam(ctx, state))
        if state is None:
            return h.summary()

        h.assert_that("默认 5 道题", lambda: _eq(len(state.exam_questions), 5))
        h.assert_that(
            "阶段进入等待作答", lambda: _eq(state.current_stage, ReviewStage.AWAITING_ANSWERS)
        )

        row = review_repository.get_review_record(owner_id, review_id=state.review_id)
        row = row or {}
        public_data = row.get("public_exam_data") or {}
        internal_data = row.get("internal_exam_data") or {}

        h.assert_that(
            "公开试卷已入库且含 5 题",
            lambda: _eq(len(public_data.get("questions") or []), 5),
        )
        h.assert_that(
            "内部试卷已入库且含 5 题",
            lambda: _eq(len(internal_data.get("questions") or []), 5),
        )
        h.assert_that(
            "公开试卷不含 standard_answer",
            lambda: _not_in("standard_answer", _dumps(public_data)),
        )
        h.assert_that(
            "公开试卷不含 grading_rubric",
            lambda: _not_in("grading_rubric", _dumps(public_data)),
        )
        h.assert_that(
            "内部试卷每题都有 standard_answer",
            lambda: _all_true(
                bool(q.get("standard_answer")) for q in internal_data.get("questions", [])
            ),
        )
        h.assert_that(
            "exam_questions 列同步为 5 题",
            lambda: _eq(len(row.get("exam_questions") or []), 5),
        )

        api_payload = to_public_exam(state)
        h.assert_that(
            "对外导出接口不含答案",
            lambda: _not_in("standard_answer", _dumps(api_payload)),
        )

        # ------------------------------------------------------------------
        h.section("[Stage 4] 提交答案（测试 6）")
        h.expect(
            "提交不存在的题号被拒绝",
            lambda: service.submit_answers(ctx, state, {"q999": "x"}),
            Exception,
        )
        state = h.check(
            "submit_answers() 保存答案",
            lambda: service.submit_answers(ctx, state, SAMPLE_ANSWERS),
        )
        if state is None:
            return h.summary()
        h.assert_that("阶段进入 grading", lambda: _eq(state.current_stage, ReviewStage.GRADING))

        row = review_repository.get_review_record(owner_id, review_id=state.review_id) or {}
        h.assert_that(
            "答案已入库",
            lambda: _eq(len(row.get("user_answers") or {}), 5),
        )

        # ------------------------------------------------------------------
        h.section("[Stage 5] 批改并保存（测试 12）")
        state = h.check("grade() 批改", lambda: service.grade(ctx, state))
        if state is None:
            return h.summary()

        report = state.grading_results
        h.assert_that("批改结果存在", lambda: _truthy(report))
        h.assert_that("原始总分 50", lambda: _eq(report.raw_total, 50.0))
        h.assert_that("百分制 72 分", lambda: _eq(report.percent_score, 72.0))

        row = review_repository.get_review_record(owner_id, review_id=state.review_id) or {}
        h.assert_that(
            "percent_score 已入库",
            lambda: _eq(float(row.get("percent_score") or 0), 72.0),
        )
        h.assert_that(
            "逐题批改结果已入库",
            lambda: _eq(len(row.get("grading_results") or []), 5),
        )
        h.assert_that(
            "薄弱知识点已入库",
            lambda: _gt(len(row.get("weak_knowledge_points") or []), 0),
        )

        # ------------------------------------------------------------------
        h.section("[Stage 6] 复习建议")
        state = h.check("recommend() 生成建议", lambda: service.recommend(ctx, state))
        if state is None:
            return h.summary()
        h.assert_that("阶段完成", lambda: _eq(state.current_stage, ReviewStage.COMPLETED))
        h.assert_that("建议非空", lambda: _gt(len(state.recommendations), 0))

        row = review_repository.get_review_record(owner_id, review_id=state.review_id) or {}
        h.assert_that(
            "建议已入库",
            lambda: _gt(len(row.get("recommendations") or []), 0),
        )
        h.assert_that(
            "status 变为 completed",
            lambda: _eq(row.get("status"), "completed"),
        )

    finally:
        h.section("[清理]")
        if uploaded_path:
            h.check("删除 Storage 对象", lambda: _delete_object(uploaded_path))
        if owner_id:
            h.check("清理测试数据", lambda: _cleanup(owner_id))

    return h.summary()


# ---------------------------------------------------------------------------
def _make_ctx() -> tuple[OwnerContext, str]:
    owner, key = owner_manager.create_owner()
    bind = device_auth.bind_device(key, "Flow Test Device")
    ctx = device_auth.verify_device(bind.device_token)
    return ctx, owner["owner_id"]


def _delete_object(storage_path: str) -> None:
    get_storage().delete_file(storage_path)


def _cleanup(owner_id: str) -> None:
    cleanup_owner(owner_id)
    assert owner_manager.get_owner(owner_id) is None, "owner 未被清理"


def _dumps(value) -> str:
    import json

    return json.dumps(value, ensure_ascii=False)


def _eq(actual, expected) -> None:
    assert actual == expected, f"期望 {expected!r}，实际 {actual!r}"


def _gt(actual, expected) -> None:
    assert actual > expected, f"期望 > {expected}，实际 {actual}"


def _truthy(value) -> None:
    assert value, f"期望非空，实际 {value!r}"


def _not_in(needle: str, haystack: str) -> None:
    assert needle not in haystack, f"不该出现 {needle!r}"


def _all_true(values) -> None:
    assert all(values), f"存在 False：{values}"


if __name__ == "__main__":
    sys.exit(main())
