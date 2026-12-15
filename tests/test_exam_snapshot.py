"""Phase 5 · Original questions remain viewable after submitting answers.

Run: python -m tests.test_exam_snapshot

Acceptance scenarios:
  1. Start a quiz and generate the exam
  2. Submit answers
  3. All original questions remain viewable after grading
  4. Original questions remain viewable after a page refresh (new service instance)
  5. Original questions remain viewable after reopening a past session
  6. User answers and per-question marks are shown correctly
  7. Standard answers are not exposed before submission
  8. A new quiz does not overwrite an old quiz

Also section [A]: pure offline tests for merging the public question snapshot with per-question review rows.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from auth import device_auth, owner_manager  # noqa: E402
from auth.models import OwnerContext, PermissionDeniedError  # noqa: E402
from database import chat_repository, review_repository  # noqa: E402
from models.exam_models import ExamPublicData  # noqa: E402
from models.flow_state import ReviewStage  # noqa: E402
from services.review_service import (  # noqa: E402
    ReviewService,
    StageError,
    graded_answers,
    public_exam_snapshot,
    to_public_exam,
    to_public_report,
)
from tests.fakes import SAMPLE_ANSWERS, SAMPLE_TEXT, make_service  # noqa: E402
from tests.harness import Harness, cleanup_owner, require_stage3_schema  # noqa: E402
from ui.components import build_question_review_rows, format_attempt_label  # noqa: E402


def main() -> int:
    h = Harness("Phase 5 · Original questions viewable after submission")

    _offline_checks(h)

    if not require_stage3_schema():
        h.skip("Original-question snapshot database tests", "migrations not applied")
        return h.summary()

    owner_ids: list[str] = []
    ctx: OwnerContext | None = None

    try:
        # ==================================================================
        h.section("[Setup] Test Owner, session, courseware text")
        created = h.check("Create test Owner + device", _make_ctx)
        if created is None:
            return h.summary()
        ctx, owner_id = created
        owner_ids.append(owner_id)

        session = h.check(
            "Create study session",
            lambda: chat_repository.create_session(owner_id, title="[TEST] Question snapshot"),
        )
        if session is None:
            return h.summary()
        session_id = session["id"]

        service = make_service()

        # ==================================================================
        h.section("[Scenario 1] Generate exam")
        state = h.check("start() creates a review", lambda: service.start(ctx, session_id))
        if state is None:
            return h.summary()
        first_review_id = state.review_id

        state = _seed_text(service, ctx, state)
        state = h.check("generate_outline() generates an outline", lambda: service.generate_outline(ctx, state))
        if state is None:
            return h.summary()
        state = h.check(
            "confirm_outline() confirms the outline",
            lambda: service.confirm_outline(ctx, state, confirmed=True),
        )
        if state is None:
            return h.summary()
        state = h.check("generate_exam() generates an exam", lambda: service.generate_exam(ctx, state))
        if state is None:
            return h.summary()

        before_row = _row(owner_id, first_review_id)
        before_snapshot = _snapshot_from_row(before_row)
        h.assert_that(
            "5 public questions are saved in the database",
            lambda: _eq(len(before_snapshot["questions"]), 5),
        )
        h.assert_that(
            "Public snapshot keeps all multiple-choice options",
            lambda: _eq(
                before_snapshot["questions"][0]["options"],
                ["A. 就绪", "B. 运行", "C. 阻塞", "D. 编译"],
            ),
        )
        h.assert_that(
            "Public snapshot contains no standard answer",
            lambda: _not_in("standard_answer", _dumps(before_snapshot)),
        )
        h.assert_that(
            "Public snapshot contains no grading rubric",
            lambda: _not_in("grading_rubric", _dumps(before_snapshot)),
        )
        h.assert_that(
            "Internal grading rubric does not enter the public columns",
            lambda: _not_in("选 D 得满分", _dumps(before_snapshot)),
        )

        # ==================================================================
        h.section("[Security] Standard answers are not exposed before submission")
        public_dict = to_public_exam(state)
        h.assert_that(
            "to_public_exam() contains no answer fields",
            lambda: _not_in("standard_answer", _dumps(public_dict)),
        )
        h.assert_that(
            "to_public_exam() contains no grading_rubric",
            lambda: _not_in("grading_rubric", _dumps(public_dict)),
        )
        rows_before_submit = build_question_review_rows(public_dict, {}, {})
        h.assert_that(
            "Review rows before submission have only questions, no standard answers",
            lambda: _all_true("standard_answer" not in row for row in rows_before_submit),
        )
        h.assert_that(
            "Review rows before submission keep the question text and options",
            lambda: _truthy(
                rows_before_submit[0]["question"] and rows_before_submit[0]["options"]
            ),
        )
        h.expect(
            "The same exam cannot be generated twice (overwrite guard)",
            lambda: service.generate_exam(ctx, state),
            StageError,
        )

        # ==================================================================
        h.section("[Scenario 2] Submit answers")
        state = h.check(
            "submit_answers() saves answers",
            lambda: service.submit_answers(ctx, state, SAMPLE_ANSWERS),
        )
        if state is None:
            return h.summary()

        submitted_row = _row(owner_id, first_review_id)
        submitted_snapshot = _snapshot_from_row(submitted_row)
        h.assert_that(
            "Question snapshot is unchanged byte-for-byte after submission",
            lambda: _eq(submitted_snapshot, before_snapshot),
        )
        h.assert_that(
            "Answers are persisted after submission",
            lambda: _eq(submitted_row.get("user_answers"), SAMPLE_ANSWERS),
        )
        h.assert_that(
            "Stage is grading after submission",
            lambda: _eq(submitted_row.get("current_stage"), "grading"),
        )

        grading_public = to_public_report(state)
        h.assert_that(
            "Original questions are still available during grading (read-only)",
            lambda: _eq(len(grading_public["exam"]["questions"]), 5),
        )
        grading_rows = build_question_review_rows(
            grading_public["exam"], state.user_answers, {}
        )
        h.assert_that(
            "During grading all 5 questions carry the user answer",
            lambda: _all_true(
                row["user_answer"] == SAMPLE_ANSWERS[row["question_id"]]
                for row in grading_rows
            ),
        )
        h.assert_that(
            "Standard answers are not shown during grading",
            lambda: _all_true("standard_answer" not in row for row in grading_rows),
        )

        # ==================================================================
        h.section("[Scenario 3] All original questions viewable after grading")
        state = h.check("grade() grades", lambda: service.grade(ctx, state))
        if state is None:
            return h.summary()
        state = h.check("recommend() generates recommendations", lambda: service.recommend(ctx, state))
        if state is None:
            return h.summary()

        graded_row = _row(owner_id, first_review_id)
        graded_snapshot = _snapshot_from_row(graded_row)
        h.assert_that(
            "Stage is completed after grading",
            lambda: _eq(graded_row.get("current_stage"), "completed"),
        )
        h.assert_that(
            "Question snapshot is unchanged byte-for-byte after grading",
            lambda: _eq(graded_snapshot, before_snapshot),
        )

        report = to_public_report(state)
        review_rows = build_question_review_rows(
            report["exam"], state.user_answers, report["grades"]
        )
        h.assert_that("Review row count is 5", lambda: _eq(len(review_rows), 5))
        h.assert_that(
            "Every question shows its marks",
            lambda: _all_true(
                row["awarded_marks"] is not None and row["full_marks"] is not None
                for row in review_rows
            ),
        )
        h.assert_that(
            "Per-question marks correspond one-to-one with question ids",
            lambda: _eq(
                {row["question_id"]: row["awarded_marks"] for row in review_rows},
                {"q1": 10.0, "q2": 0.0, "q3": 10.0, "q4": 10.0, "q5": 6.0},
            ),
        )
        h.assert_that(
            "Question 2 user answer is A (matches the grading result)",
            lambda: _eq(review_rows[1]["user_answer"], "A"),
        )
        h.assert_that(
            "Every question has a standard answer (allowed to display after grading)",
            lambda: _all_true(row["standard_answer"] for row in review_rows),
        )
        h.assert_that(
            "Multiple-choice options are still complete after grading",
            lambda: _eq(review_rows[0]["options"], before_snapshot["questions"][0]["options"]),
        )
        h.assert_that(
            "Weak knowledge points are kept below the pass line",
            lambda: _gt(len(report["weak_points"]), 0),
        )
        h.assert_that(
            "Weak knowledge points are persisted",
            lambda: _gt(len(graded_row.get("weak_knowledge_points") or []), 0),
        )
        h.assert_that(
            "Recommendations are persisted",
            lambda: _gt(len(graded_row.get("recommendations") or []), 0),
        )

        # ==================================================================
        h.section("[Scenario 4] Refresh page (brand-new service instance)")
        fresh = make_service()
        reloaded = h.check(
            "New instance recovers the completed quiz from the database",
            lambda: fresh.load(ctx, first_review_id),
        )
        if reloaded is None:
            return h.summary()
        h.assert_that(
            "Question text is identical after refresh",
            lambda: _eq(
                [q.question for q in reloaded.exam_questions],
                [q["question"] for q in before_snapshot["questions"]],
            ),
        )
        h.assert_that(
            "Options are identical after refresh",
            lambda: _eq(
                reloaded.exam_questions[0].options,
                before_snapshot["questions"][0]["options"],
            ),
        )
        h.assert_that(
            "User answers are consistent after refresh",
            lambda: _eq(reloaded.user_answers, SAMPLE_ANSWERS),
        )
        h.assert_that(
            "Percent score is consistent after refresh",
            lambda: _eq(reloaded.grading_results.percent_score, 72.0),
        )
        h.assert_that(
            "Per-question marks can still be generated after refresh",
            lambda: _all_true(
                row["awarded_marks"] is not None
                for row in build_question_review_rows(
                    to_public_report(reloaded)["exam"],
                    reloaded.user_answers,
                    to_public_report(reloaded)["grades"],
                )
            ),
        )

        # The column-rebuild path (simulating a corrupt/missing flow_state) must also recover questions and weak points
        columns_only = h.check(
            "Column-rebuild fallback path recovers",
            lambda: fresh._rebuild_from_row(ctx, _row(owner_id, first_review_id)),
        )
        if columns_only is not None:
            h.assert_that(
                "Fallback path question count is correct",
                lambda: _eq(len(columns_only.exam_questions), 5),
            )
            h.assert_that(
                "Fallback path keeps weak knowledge points",
                lambda: _gt(len(columns_only.grading_results.weak_points), 0),
            )
            h.assert_that(
                "Fallback path keeps recommendations",
                lambda: _gt(len(columns_only.recommendations), 0),
            )

        # ==================================================================
        h.section("[Scenario 5] Reopen a past session")
        attempts = h.check(
            "list_attempts() summarizes the quiz history",
            lambda: fresh.list_attempts(ctx, session_id),
        )
        if attempts is not None:
            h.assert_that("1 quiz in history", lambda: _eq(len(attempts), 1))
            h.assert_that(
                "Quiz history summary includes question count and score",
                lambda: _eq(
                    (attempts[0]["question_count"], attempts[0]["percent_score"]),
                    (5, 72.0),
                ),
            )
            h.assert_that(
                "Quiz history summary leaks no question content",
                lambda: _not_in("standard_answer", _dumps(attempts)),
            )
            h.assert_that(
                "Dropdown label can be generated",
                lambda: _in("Quiz #1", format_attempt_label(attempts[0])),
            )

        reopened = h.check(
            "find_latest_for_session() reopens the session",
            lambda: make_service().find_latest_for_session(ctx, session_id),
        )
        if reopened is not None:
            h.assert_that(
                "Reopening locates the same quiz",
                lambda: _eq(reopened.review_id, first_review_id),
            )
            h.assert_that(
                "Original questions still exist after reopening",
                lambda: _eq(len(reopened.exam_questions), 5),
            )

        # ==================================================================
        h.section("[Scenario 8] A new quiz does not overwrite an old quiz")
        old_row = _row(owner_id, first_review_id)
        retaken = h.check(
            "retake() generates a new quiz",
            lambda: fresh.retake(ctx, reloaded),
        )
        if retaken is None:
            return h.summary()

        h.assert_that(
            "retake returns a new review_id",
            lambda: _neq(retaken.review_id, first_review_id),
        )
        h.assert_that(
            "attempt_no increments to 2 after retake",
            lambda: _eq(retaken.attempt_no, 2),
        )
        h.assert_that(
            "New quiz is awaiting answers",
            lambda: _eq(retaken.current_stage, ReviewStage.AWAITING_ANSWERS),
        )

        after_row = _row(owner_id, first_review_id)
        h.assert_that(
            "Old record question snapshot is unchanged by even one byte",
            lambda: _eq(_snapshot_from_row(after_row), _snapshot_from_row(old_row)),
        )
        h.assert_that(
            "Old record answers still exist",
            lambda: _eq(after_row.get("user_answers"), SAMPLE_ANSWERS),
        )
        h.assert_that(
            "Old record grading results still exist",
            lambda: _eq(len(after_row.get("grading_results") or []), 5),
        )
        h.assert_that(
            "Old record stage is still completed",
            lambda: _eq(after_row.get("current_stage"), "completed"),
        )
        h.assert_that(
            "Old record updated_at was not rewritten",
            lambda: _eq(after_row.get("updated_at"), old_row.get("updated_at")),
        )

        both = h.check("Quiz history becomes 2 rows", lambda: fresh.list_attempts(ctx, session_id))
        if both is not None:
            h.assert_that(
                "Quiz history includes both old and new",
                lambda: _eq(
                    {item["review_id"] for item in both},
                    {first_review_id, retaken.review_id},
                ),
            )
            h.assert_that(
                "The latest is first",
                lambda: _eq(both[0]["review_id"], retaken.review_id),
            )

        h.assert_that(
            "find_latest_for_session() points to the new quiz",
            lambda: _eq(
                fresh.find_latest_for_session(ctx, session_id).review_id,
                retaken.review_id,
            ),
        )
        h.assert_that(
            "Old quiz can still be opened read-only by id",
            lambda: _eq(
                fresh.load_attempt(ctx, first_review_id).grading_results.percent_score,
                72.0,
            ),
        )

        # Old quiz questions remain renderable after a new quiz is generated
        old_public = to_public_report(fresh.load_attempt(ctx, first_review_id))
        old_rows = build_question_review_rows(
            old_public["exam"], SAMPLE_ANSWERS, old_public["grades"]
        )
        h.assert_that(
            "Old quiz question text is still complete after a new quiz is generated",
            lambda: _eq(
                [row["question"] for row in old_rows],
                [q["question"] for q in before_snapshot["questions"]],
            ),
        )

        # Mistake practice also creates a new record
        second_row = _row(owner_id, retaken.review_id)
        second_snapshot = _snapshot_from_row(second_row)
        retaken_state = fresh.load_attempt(ctx, retaken.review_id)
        retaken_state = fresh.submit_answers(
            ctx,
            retaken_state,
            {"q1": "A", "q2": "A", "q3": "错", "q4": "乱写", "q5": "只答一点"},
        )
        retaken_state = fresh.grade(ctx, retaken_state)
        weak_state = h.check(
            "retake_weak() practices mistakes only",
            lambda: fresh.retake_weak(ctx, retaken_state),
        )
        if weak_state is not None:
            h.assert_that(
                "Mistake practice is also a new review",
                lambda: _neq(weak_state.review_id, retaken.review_id),
            )
            h.assert_that(
                "Second retake has attempt_no 3",
                lambda: _eq(weak_state.attempt_no, 3),
            )
            h.assert_that(
                "Second quiz questions were not overwritten",
                lambda: _eq(
                    _snapshot_from_row(_row(owner_id, retaken.review_id)),
                    second_snapshot,
                ),
            )

        # ==================================================================
        h.section("[Security] Read-only historical snapshot export still leaks no internal exam")
        snapshot_export = public_exam_snapshot(_row(owner_id, first_review_id))
        h.assert_that(
            "public_exam_snapshot() contains no standard_answer",
            lambda: _not_in("standard_answer", _dumps(snapshot_export)),
        )
        h.assert_that(
            "graded_answers() contains only display fields for grading",
            lambda: _eq(
                sorted(graded_answers(_row(owner_id, first_review_id))["q1"].keys()),
                sorted(
                    [
                        "awarded_marks",
                        "explanation",
                        "full_marks",
                        "grading_status",
                        "knowledge_point",
                        "score_basis",
                        "standard_answer",
                        "user_answer",
                    ]
                ),
            ),
        )
        reloaded_public = ExamPublicData.model_validate(snapshot_export)
        h.assert_that(
            "Snapshot is losslessly restored by ExamPublicData",
            lambda: _eq(len(reloaded_public.questions), 5),
        )

        # ==================================================================
        h.section("[Isolation] Other Owners cannot read")
        other = h.check("Create Owner B + device", _make_ctx)
        if other is not None:
            other_ctx, other_owner = other
            owner_ids.append(other_owner)
            h.expect(
                "Owner B cannot load another Owner quiz history",
                lambda: fresh.load_attempt(other_ctx, first_review_id),
                PermissionDeniedError,
            )
            h.expect(
                "Owner B cannot list another Owner session quizzes",
                lambda: fresh.list_attempts(other_ctx, session_id),
                PermissionDeniedError,
            )

    finally:
        h.section("[Cleanup]")
        h.check("Clean up test data", lambda: _cleanup(owner_ids))

    return h.summary()


# ---------------------------------------------------------------------------
# [A] Pure offline tests
# ---------------------------------------------------------------------------
def _offline_checks(h: Harness) -> None:
    h.section("[A1] Review row merge (pure function, no database)")
    exam = {
        "exam_id": "e1",
        "title": "测验",
        "total_marks": 30,
        "questions": [
            {
                "question_id": "q1",
                "question_type": "multiple_choice",
                "question": "哪个不是进程状态？",
                "options": ["A. 就绪", "B. 运行", "C. 阻塞", "D. 编译"],
                "marks": 10,
                "chapter": "第 2 章",
                "knowledge_point": "进程状态",
                "difficulty": "easy",
            },
            {
                "question_id": "q2",
                "question_type": "fill_in_blank",
                "question": "调度算法叫 ______。",
                "options": None,
                "marks": 10,
                "chapter": None,
                "knowledge_point": "时间片轮转",
                "difficulty": "medium",
            },
            {
                "question_id": "q3",
                "question_type": "short_answer",
                "question": "简述进程与线程的区别。",
                "options": None,
                "marks": 10,
                "chapter": None,
                "knowledge_point": "进程与线程的区别",
                "difficulty": "hard",
            },
        ],
    }
    answers = {"q1": "A", "q2": "", "q3": "进程是资源单位"}
    grades = {
        "q1": {
            "user_answer": "A",
            "standard_answer": "D",
            "full_marks": 10.0,
            "awarded_marks": 0.0,
            "grading_status": "incorrect",
            "explanation": "答案错误。",
            "knowledge_point": "进程状态",
            "score_basis": "客观题按标准答案精确匹配",
        }
    }

    rows = build_question_review_rows(exam, answers, grades)
    h.assert_that("One row per question", lambda: _eq(len(rows), 3))
    h.assert_that("Question order is correct", lambda: _eq([r["index"] for r in rows], [1, 2, 3]))
    h.assert_that(
        "Question text is kept as-is",
        lambda: _eq(rows[0]["question"], "哪个不是进程状态？"),
    )
    h.assert_that("Multiple-choice options are complete", lambda: _eq(len(rows[0]["options"] or []), 4))
    h.assert_that("Fill-in-the-blank has no options", lambda: _eq(rows[1]["options"], None))
    h.assert_that("Graded question has marks", lambda: _eq(rows[0]["awarded_marks"], 0.0))
    h.assert_that("Ungraded question is marked pending", lambda: _eq(rows[1]["status_label"], "🕓 Pending grading"))
    h.assert_that("Ungraded question has no standard answer", lambda: _all_true("standard_answer" not in rows[i] for i in (1, 2)))
    h.assert_that(
        "Unanswered fill-in shows an empty answer",
        lambda: _eq(rows[1]["user_answer"], ""),
    )
    h.assert_that(
        "Short-answer keeps the user answer",
        lambda: _eq(rows[2]["user_answer"], "进程是资源单位"),
    )
    h.assert_that(
        "Grading status label is correct",
        lambda: _eq(rows[0]["status_label"], "❌ Incorrect"),
    )

    # If answer fields appear in the public exam, the merge logic must not pass them through (defense in depth)
    h.assert_that(
        "Internal answer fields do not enter review rows via the snapshot",
        lambda: _not_in("grading_rubric", _dumps(rows)),
    )

    h.assert_that(
        "Empty exam returns an empty list",
        lambda: _eq(build_question_review_rows(None, None, None), []),
    )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _make_ctx() -> tuple[OwnerContext, str]:
    owner, key = owner_manager.create_owner()
    bind = device_auth.bind_device(key, "Snapshot Test Device")
    return device_auth.verify_device(bind.device_token), owner["owner_id"]


def _seed_text(service: ReviewService, ctx: OwnerContext, state):
    """Skip Storage and put the courseware text straight into state."""
    state.extracted_text = SAMPLE_TEXT
    state.source_filename = "demo.md"
    state.current_stage = ReviewStage.OUTLINE
    return service.save(ctx, state)


def _row(owner_id: str, review_id: str) -> dict:
    row = review_repository.get_review_record(owner_id, review_id=review_id)
    assert row is not None, f"review record does not exist: {review_id}"
    return row


def _snapshot_from_row(row: dict) -> dict:
    return public_exam_snapshot(row)


def _cleanup(owner_ids: list[str]) -> None:
    for owner_id in owner_ids:
        cleanup_owner(owner_id)
        assert owner_manager.get_owner(owner_id) is None, f"owner {owner_id} was not cleaned up"


def _dumps(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _eq(actual, expected) -> None:
    assert actual == expected, f"Expected {expected!r}, got {actual!r}"


def _neq(a, b) -> None:
    assert a != b, f"Values should differ: {a!r}"


def _gt(actual, expected) -> None:
    assert actual > expected, f"Expected > {expected}, got {actual}"


def _truthy(value) -> None:
    assert value, f"Expected a truthy value, got {value!r}"


def _in(needle: str, haystack: str) -> None:
    assert needle in haystack, f"{needle!r} is not present"


def _not_in(needle: str, haystack: str) -> None:
    assert needle not in haystack, f"{needle!r} should not appear"


def _all_true(values) -> None:
    items = list(values)
    assert all(items), f"Contains False: {items}"


if __name__ == "__main__":
    sys.exit(main())
