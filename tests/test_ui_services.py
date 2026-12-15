"""Phase 4 · UI service layer and formatting tests.

Run: python -m tests.test_ui_services

Two parts:
  A. Pure functions (no database/network)
  B. Real Supabase (requires migrations 0002 + 0003 to be applied)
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
    h = Harness("Phase 4 · UI service layer")

    # ==================================================================
    h.section("[A1] Outline Markdown")
    outline = _outline()
    md = components.outline_to_markdown(outline)
    h.assert_that("Contains the course name", lambda: _in("操作系统", md))
    h.assert_that("Contains the chapter heading", lambda: _in("### 1. 第 1 章", md))
    h.assert_that("Contains the key marker", lambda: _in("🔴 Key", md))
    h.assert_that("Contains a definition", lambda: _in("📖", md))
    h.assert_that("Contains core concepts", lambda: _in("Core concepts", md))

    # ==================================================================
    h.section("[A2] Report Markdown and counts")
    report = _report()
    report_md = components.report_to_markdown(report)
    h.assert_that(
        "Contains the 100-point score", lambda: _in(f"{report.percent_score:g}", report_md)
    )
    h.assert_that("Contains the weak knowledge point", lambda: _in("进程与线程的区别", report_md))
    counts = components.report_summary_counts(report)
    h.assert_that("1 correct question", lambda: _eq(counts["correct"], 1))
    h.assert_that("1 incorrect question", lambda: _eq(counts["incorrect"], 1))
    h.assert_that("1 partially correct question", lambda: _eq(counts["partial"], 1))

    # ==================================================================
    h.section("[A3] Stage and question type labels")
    h.assert_that(
        "Stage label", lambda: _eq(components.stage_label(ReviewStage.AWAITING_ANSWERS), "Answering")
    )
    h.assert_that(
        "Stage label accepts a string",
        lambda: _eq(components.stage_label("completed"), "Completed"),
    )
    h.assert_that(
        "Question type label", lambda: _eq(components.question_type_label("multiple_choice"), "Multiple choice")
    )
    h.assert_that("Time formatting", lambda: _eq(components.fmt_dt("2026-12-12T21:00:00+00:00"), "2026-12-12 21:00"))
    h.assert_that("Empty time", lambda: _eq(components.fmt_dt(None), "—"))
    h.assert_that("Truncation", lambda: _eq(components.truncate("a" * 20, 10), "a" * 9 + "…"))
    h.assert_that("Score emoji", lambda: _eq(components.score_emoji(95), "🏆"))

    # ==================================================================
    h.section("[A4] Outline subset (mistake practice)")
    subset = outline.subset(["时间片轮转"])
    h.assert_that("Only 1 knowledge point remains", lambda: _eq(len(subset.all_topics()), 1))
    h.assert_that(
        "Keeps the specified knowledge point",
        lambda: _eq(subset.all_topics()[0].name, "时间片轮转"),
    )
    h.assert_that("Returns an empty outline when nothing matches", lambda: _eq(len(outline.subset(["不存在"]).all_topics()), 0))

    # ==================================================================
    h.section("[A5] Course tutor (fake runner)")
    qa = QATeacher(runner=lambda d, e: "## 时间片轮转\n\n- 固定时间片\n- 避免独占")
    answer = h.check("answer() returns Markdown", lambda: qa.answer("什么是时间片轮转？", SAMPLE_TEXT))
    if answer:
        h.assert_that("Answer is non-empty", lambda: _gt(len(answer), 10))
        h.assert_that("Preserves Markdown structure", lambda: _in("##", answer))

    fenced = QATeacher(runner=lambda d, e: "```\n正文内容\n```")
    h.assert_that(
        "Strips code-fence wrapping",
        lambda: _eq(fenced.answer("q", SAMPLE_TEXT), "正文内容"),
    )
    h.expect("Rejects an empty question", lambda: qa.answer("   ", SAMPLE_TEXT), ValueError)
    h.expect(
        "Raises on an empty answer",
        lambda: QATeacher(runner=lambda d, e: "   ").answer("q", SAMPLE_TEXT),
        RuntimeError,
    )

    # ==================================================================
    h.section("[B] Database integration")
    if not require_stage2_schema() or not require_stage3_schema():
        h.skip("UI service layer database tests", "migrations not applied")
        return h.summary()

    owner_ids: list[str] = []
    ctx: OwnerContext | None = None
    storage_path: str | None = None

    try:
        ctx, owner_id, _ = h.check("Create test Owner + device", _make_ctx)
        if ctx is None:
            return h.summary()
        owner_ids.append(owner_id)

        session = h.check("chat_service.create_session", lambda: chat_service.create_session(ctx))
        if session is None:
            return h.summary()

        sessions = chat_service.list_sessions(ctx)
        h.assert_that("Session appears in the list", lambda: _in(session["id"], [s["id"] for s in sessions]))

        h.check(
            "chat_service.add_message",
            lambda: chat_service.add_message(ctx, session["id"], "user", "你好"),
        )
        messages = chat_service.list_messages(ctx, session["id"])
        h.assert_that("Message was saved", lambda: _eq(len(messages), 1))
        h.assert_that("Message content is correct", lambda: _eq(messages[0]["content"], "你好"))

        h.expect(
            "Rejects an empty message",
            lambda: chat_service.add_message(ctx, session["id"], "user", "   "),
            Exception,
        )

        # --- File service ----------------------------------------------
        record = h.check(
            "file_service.upload_courseware",
            lambda: file_service.upload_courseware(
                ctx, session["id"], "ui-test.md", SAMPLE_TEXT.encode("utf-8")
            ),
        )
        if record is not None:
            storage_path = record["storage_path"]
            h.assert_that("Metadata contains storage_path", lambda: _truthy(record.get("storage_path")))
            h.assert_that(
                "Text was extracted",
                lambda: _gt(len(record.get("extracted_text") or ""), 20),
            )
            files = file_service.list_courseware(ctx, session_id=session["id"])
            h.assert_that("Courseware appears in the list", lambda: _eq(len(files), 1))

        # --- Review + retake --------------------------------------------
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

        h.assert_that("Grading completed", lambda: _truthy(state.grading_results))
        h.assert_that("Identifies weak points", lambda: _gte(len(state.grading_results.weak_points), 1))

        first_exam_id = state.public_exam.exam_id
        first_review_id = state.review_id
        retaken = h.check("retake() generates a new quiz", lambda: service.retake(ctx, state))
        if retaken is not None:
            h.assert_that(
                "Generated a new exam", lambda: _neq(retaken.public_exam.exam_id, first_exam_id)
            )
            h.assert_that(
                "New exam still has 5 questions", lambda: _eq(len(retaken.exam_questions), 5)
            )
            h.assert_that(
                "Retake created a new review record (does not overwrite the old paper)",
                lambda: _neq(retaken.review_id, first_review_id),
            )
            h.assert_that(
                "Old review record is still readable and keeps its exam",
                lambda: _eq(
                    len(
                        service.load(ctx, first_review_id).public_exam.questions
                    ),
                    5,
                ),
            )
            h.assert_that(
                "Quiz history list contains both old and new attempts",
                lambda: _eq(len(service.list_attempts(ctx, session["id"])), 2),
            )

        h.expect(
            "The same exam cannot be generated twice",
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
            "Weak points appear again after the retake", lambda: _gte(len(weak_state.grading_results.weak_points), 1)
        )
        h.check(
            "retake_weak() practices mistakes only",
            lambda: service.retake_weak(ctx, weak_state),
        )

        # --- Delete session (soft delete) -------------------------------
        h.check("delete_session soft-deletes", lambda: chat_service.delete_session(ctx, session["id"]))
        remaining = [s["id"] for s in chat_service.list_sessions(ctx)]
        h.assert_that("Disappears from the list after soft delete", lambda: _not_in(session["id"], remaining))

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
        h.section("[cleanup]")
        h.check("Clean up test data", lambda: _cleanup(owner_ids))

    return h.summary()


# ---------------------------------------------------------------------------
# Test data builders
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
        assert owner_manager.get_owner(owner_id) is None, "owner was not cleaned up"


def _eq(actual, expected) -> None:
    assert actual == expected, f"Expected {expected!r}, got {actual!r}"


def _neq(a, b) -> None:
    assert a != b, f"Values should differ: {a!r}"


def _gt(actual, expected) -> None:
    assert actual > expected, f"Expected > {expected}, got {actual}"


def _gte(actual, expected) -> None:
    assert actual >= expected, f"Expected >= {expected}, got {actual}"


def _truthy(value) -> None:
    assert value, f"Expected a truthy value, got {value!r}"


def _in(needle, haystack) -> None:
    assert needle in haystack, f"{needle!r} is not present"


def _not_in(needle, haystack) -> None:
    assert needle not in haystack, f"{needle!r} should not appear"


if __name__ == "__main__":
    sys.exit(main())
