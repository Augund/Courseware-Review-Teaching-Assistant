"""第四阶段 · UI 服务层与格式化测试。

运行：python -m tests.test_ui_services

分两部分：
  A. 纯函数（无需数据库/网络）
  B. 真实 Supabase（需要 0002 + 0003 迁移已执行）
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agents.qa_teacher import QATeacher  # noqa: E402
from auth import device_auth, owner_manager  # noqa: E402
from auth.models import OwnerContext  # noqa: E402
from models.flow_state import ReviewStage  # noqa: E402
from models.grading_models import (  # noqa: E402
    GradingReport,
    GradingStatus,
    QuestionGrade,
    WeakPoint,
)
from models.outline_models import CourseOutline  # noqa: E402
from services import chat_service, file_service  # noqa: E402
from services.review_service import ReviewService, StageError  # noqa: E402
from tests.fakes import SAMPLE_TEXT, make_service, outline_runner  # noqa: E402
from tests.harness import (  # noqa: E402
    Harness,
    cleanup_owner,
    require_stage2_schema,
    require_stage3_schema,
)
from ui import components  # noqa: E402


def main() -> int:
    h = Harness("第四阶段 · UI 服务层")

    # ==================================================================
    h.section("[A1] 大纲 Markdown")
    outline = _outline()
    md = components.outline_to_markdown(outline)
    h.assert_that("包含课程名", lambda: _in("操作系统", md))
    h.assert_that("包含章节标题", lambda: _in("### 1. 第 1 章", md))
    h.assert_that("包含重点标记", lambda: _in("🔴 重点", md))
    h.assert_that("包含定义", lambda: _in("📖", md))
    h.assert_that("包含核心概念", lambda: _in("核心概念", md))

    # ==================================================================
    h.section("[A2] 报告 Markdown 与统计")
    report = _report()
    report_md = components.report_to_markdown(report)
    h.assert_that(
        "包含百分制得分", lambda: _in(f"{report.percent_score:g}", report_md)
    )
    h.assert_that("包含薄弱知识点", lambda: _in("进程与线程的区别", report_md))
    counts = components.report_summary_counts(report)
    h.assert_that("正确题数为 1", lambda: _eq(counts["correct"], 1))
    h.assert_that("错误题数为 1", lambda: _eq(counts["incorrect"], 1))
    h.assert_that("部分正确为 1", lambda: _eq(counts["partial"], 1))

    # ==================================================================
    h.section("[A3] 阶段与题型文案")
    h.assert_that(
        "阶段文案", lambda: _eq(components.stage_label(ReviewStage.AWAITING_ANSWERS), "答题中")
    )
    h.assert_that(
        "阶段文案支持字符串",
        lambda: _eq(components.stage_label("completed"), "已完成"),
    )
    h.assert_that(
        "题型文案", lambda: _eq(components.question_type_label("multiple_choice"), "单选题")
    )
    h.assert_that("时间格式化", lambda: _eq(components.fmt_dt("2026-12-12T21:00:00+00:00"), "2026-12-12 21:00"))
    h.assert_that("空时间", lambda: _eq(components.fmt_dt(None), "—"))
    h.assert_that("截断", lambda: _eq(components.truncate("a" * 20, 10), "a" * 9 + "…"))
    h.assert_that("分数表情", lambda: _eq(components.score_emoji(95), "🏆"))

    # ==================================================================
    h.section("[A4] 大纲子集（错题重练）")
    subset = outline.subset(["时间片轮转"])
    h.assert_that("只剩 1 个知识点", lambda: _eq(len(subset.all_topics()), 1))
    h.assert_that(
        "保留的是指定知识点",
        lambda: _eq(subset.all_topics()[0].name, "时间片轮转"),
    )
    h.assert_that("找不到时返回空大纲", lambda: _eq(len(outline.subset(["不存在"]).all_topics()), 0))

    # ==================================================================
    h.section("[A5] 答疑老师（假 runner）")
    qa = QATeacher(runner=lambda d, e: "## 时间片轮转\n\n- 固定时间片\n- 避免独占")
    answer = h.check("answer() 返回 Markdown", lambda: qa.answer("什么是时间片轮转？", SAMPLE_TEXT))
    if answer:
        h.assert_that("回答非空", lambda: _gt(len(answer), 10))
        h.assert_that("保留 Markdown 结构", lambda: _in("##", answer))

    fenced = QATeacher(runner=lambda d, e: "```\n正文内容\n```")
    h.assert_that(
        "去掉代码块包裹",
        lambda: _eq(fenced.answer("q", SAMPLE_TEXT), "正文内容"),
    )
    h.expect("空问题被拒绝", lambda: qa.answer("   ", SAMPLE_TEXT), ValueError)
    h.expect(
        "空回答抛错",
        lambda: QATeacher(runner=lambda d, e: "   ").answer("q", SAMPLE_TEXT),
        RuntimeError,
    )

    # ==================================================================
    h.section("[B] 数据库集成")
    if not require_stage2_schema() or not require_stage3_schema():
        h.skip("UI 服务层数据库测试", "迁移未执行")
        return h.summary()

    owner_ids: list[str] = []
    ctx: OwnerContext | None = None
    storage_path: str | None = None

    try:
        ctx, owner_id, _ = h.check("创建测试 Owner + 设备", _make_ctx)
        if ctx is None:
            return h.summary()
        owner_ids.append(owner_id)

        session = h.check("chat_service.create_session", lambda: chat_service.create_session(ctx))
        if session is None:
            return h.summary()

        sessions = chat_service.list_sessions(ctx)
        h.assert_that("会话出现在列表里", lambda: _in(session["id"], [s["id"] for s in sessions]))

        h.check(
            "chat_service.add_message",
            lambda: chat_service.add_message(ctx, session["id"], "user", "你好"),
        )
        messages = chat_service.list_messages(ctx, session["id"])
        h.assert_that("消息已保存", lambda: _eq(len(messages), 1))
        h.assert_that("消息内容正确", lambda: _eq(messages[0]["content"], "你好"))

        h.expect(
            "空消息被拒绝",
            lambda: chat_service.add_message(ctx, session["id"], "user", "   "),
            Exception,
        )

        # --- 文件服务 ---------------------------------------------------
        record = h.check(
            "file_service.upload_courseware",
            lambda: file_service.upload_courseware(
                ctx, session["id"], "ui-test.md", SAMPLE_TEXT.encode("utf-8")
            ),
        )
        if record is not None:
            storage_path = record["storage_path"]
            h.assert_that("元数据含 storage_path", lambda: _truthy(record.get("storage_path")))
            h.assert_that(
                "文本已解析",
                lambda: _gt(len(record.get("extracted_text") or ""), 20),
            )
            files = file_service.list_courseware(ctx, session_id=session["id"])
            h.assert_that("课件出现在列表里", lambda: _eq(len(files), 1))

        # --- 复习 + 重练 ------------------------------------------------
        service = make_service()
        state = service.start(ctx, session["id"])
        state.extracted_text = SAMPLE_TEXT
        state.current_stage = ReviewStage.OUTLINE
        state = service.save(ctx, state)
        state = service.generate_outline(ctx, state)
        state = service.confirm_outline(ctx, state, confirmed=True)
        state = service.generate_exam(ctx, state)
        state = service.submit_answers(ctx, state, {"q1": "D", "q2": "A", "q3": "对", "q4": "RR", "q5": "只答了一半"})
        state = service.grade(ctx, state)

        h.assert_that("批改完成", lambda: _truthy(state.grading_results))
        h.assert_that("识别出薄弱点", lambda: _gte(len(state.grading_results.weak_points), 1))

        first_exam_id = state.public_exam.exam_id
        first_review_id = state.review_id
        retaken = h.check("retake() 重新出题", lambda: service.retake(ctx, state))
        if retaken is not None:
            h.assert_that(
                "生成了新试卷", lambda: _neq(retaken.public_exam.exam_id, first_exam_id)
            )
            h.assert_that(
                "新试卷题目数仍为 5", lambda: _eq(len(retaken.exam_questions), 5)
            )
            h.assert_that(
                "重练创建了新复习记录（不覆盖旧卷）",
                lambda: _neq(retaken.review_id, first_review_id),
            )
            h.assert_that(
                "旧复习记录仍可读且保留原卷",
                lambda: _eq(
                    len(
                        service.load(ctx, first_review_id).public_exam.questions
                    ),
                    5,
                ),
            )
            h.assert_that(
                "历史测验列表包含新旧两次",
                lambda: _eq(len(service.list_attempts(ctx, session["id"])), 2),
            )

        h.expect(
            "同一份试卷不能二次出题",
            lambda: service.generate_exam(ctx, retaken),
            StageError,
        )

        weak_state = service.submit_answers(
            ctx,
            retaken,
            {"q1": "A", "q2": "A", "q3": "错", "q4": "乱写", "q5": "只答了一点"},
        )
        weak_state = service.grade(ctx, weak_state)
        h.assert_that(
            "重练后又出现薄弱点", lambda: _gte(len(weak_state.grading_results.weak_points), 1)
        )
        h.check(
            "retake_weak() 只练错题",
            lambda: service.retake_weak(ctx, weak_state),
        )

        # --- 删除会话（软删除）------------------------------------------
        h.check("delete_session 软删除", lambda: chat_service.delete_session(ctx, session["id"]))
        remaining = [s["id"] for s in chat_service.list_sessions(ctx)]
        h.assert_that("软删除后从列表消失", lambda: _not_in(session["id"], remaining))

        h.check(
            "delete_courseware",
            lambda: file_service.delete_courseware(ctx, record["id"]) if record else None,
        )

    finally:
        if storage_path:
            try:
                from storage.file_storage import get_storage

                get_storage().delete_file(storage_path)
            except Exception:  # noqa: BLE001
                pass
        h.section("[清理]")
        h.check("清理测试数据", lambda: _cleanup(owner_ids))

    return h.summary()


# ---------------------------------------------------------------------------
# 构造测试数据
# ---------------------------------------------------------------------------
def _outline() -> CourseOutline:
    return make_service()._outline_teacher.generate(SAMPLE_TEXT)


def _report() -> GradingReport:
    grades = [
        QuestionGrade(
            question_id="q1", user_answer="D", standard_answer="D",
            full_marks=10, awarded_marks=10, grading_status=GradingStatus.CORRECT,
            knowledge_point="进程状态",
        ),
        QuestionGrade(
            question_id="q2", user_answer="A", standard_answer="B",
            full_marks=10, awarded_marks=0, grading_status=GradingStatus.INCORRECT,
            knowledge_point="进程与线程的区别",
        ),
        QuestionGrade(
            question_id="q5", user_answer="一半", standard_answer="完整",
            full_marks=10, awarded_marks=6, grading_status=GradingStatus.PARTIAL,
            knowledge_point="进程与线程的区别",
        ),
    ]
    report = GradingReport(grades=grades)
    report.weak_points = [
        WeakPoint(
            knowledge_point="进程与线程的区别",
            total_marks=20, lost_marks=14, mastery=0.3,
        )
    ]
    return report.recompute()


# ---------------------------------------------------------------------------
def _make_ctx() -> tuple[OwnerContext, str, str]:
    owner, key = owner_manager.create_owner()
    bind = device_auth.bind_device(key, "UI Test Device")
    return device_auth.verify_device(bind.device_token), owner["owner_id"], bind.device_token


def _cleanup(owner_ids: list[str]) -> None:
    for owner_id in owner_ids:
        cleanup_owner(owner_id)
        assert owner_manager.get_owner(owner_id) is None, "owner 未被清理"


def _eq(actual, expected) -> None:
    assert actual == expected, f"期望 {expected!r}，实际 {actual!r}"


def _neq(a, b) -> None:
    assert a != b, f"两者不应相等：{a!r}"


def _gt(actual, expected) -> None:
    assert actual > expected, f"期望 > {expected}，实际 {actual}"


def _gte(actual, expected) -> None:
    assert actual >= expected, f"期望 >= {expected}，实际 {actual}"


def _truthy(value) -> None:
    assert value, f"期望非空，实际 {value!r}"


def _in(needle, haystack) -> None:
    assert needle in haystack, f"{needle!r} 不在其中"


def _not_in(needle, haystack) -> None:
    assert needle not in haystack, f"{needle!r} 不应出现"


if __name__ == "__main__":
    sys.exit(main())
