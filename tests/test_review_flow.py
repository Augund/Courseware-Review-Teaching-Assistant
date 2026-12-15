"""Phase 3 · Full flow test (real Supabase, fake LLM).

Run: python -m tests.test_review_flow

Coverage:
  Test 2  The outline is saved to Supabase
  Test 4  Questions are saved to the database
  Test 5  Standard answers do not appear in public data
  Test 6  User answers are saved
  Test 12 The full grading result is saved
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
    h = Harness("Phase 3 · Full flow (database)")
    if not require_stage3_schema():
        return 2

    ctx: OwnerContext | None = None
    owner_id = ""
    uploaded_path: str | None = None

    try:
        # ------------------------------------------------------------------
        h.section("[Setup] Identity, session, courseware upload")
        ctx, owner_id = h.check("Create test Owner and device", _make_ctx)
        if ctx is None:
            return h.summary()

        session = h.check(
            "Create study session",
            lambda: chat_repository.create_session(owner_id, title="[TEST] Phase 3 flow"),
        )
        if session is None:
            return h.summary()

        storage = get_storage()
        upload = h.check(
            "Upload sample courseware to the private bucket",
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
            "Write courseware metadata",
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
        h.section("[Stage 0] Create review")
        state = h.check("start() creates a review record", lambda: service.start(ctx, session["id"]))
        if state is None:
            return h.summary()
        h.assert_that("Initial stage is idle", lambda: _eq(state.current_stage, ReviewStage.IDLE))
        h.assert_that("review_id is generated", lambda: _truthy(state.review_id))

        # ------------------------------------------------------------------
        h.section("[Stage 1] Read courseware")
        state = h.check(
            "attach_file() downloads from Storage and extracts text",
            lambda: service.attach_file(ctx, state, file_row["id"]),
        )
        if state is None:
            return h.summary()
        h.assert_that("Text is extracted", lambda: _gt(len(state.extracted_text), 50))
        h.assert_that("Stage advances to outline", lambda: _eq(state.current_stage, ReviewStage.OUTLINE))

        db_file = file_repository.get_file_metadata(file_row["id"], owner_id)
        h.assert_that(
            "Extracted text is written back to uploaded_files.extracted_text",
            lambda: _gt(len((db_file or {}).get("extracted_text") or ""), 50),
        )

        # ------------------------------------------------------------------
        h.section("[Stage 2] Generate and save outline (Test 2)")
        h.expect(
            "Rejects generation in the wrong stage",
            lambda: service.generate_exam(ctx, state),
            StageError,
        )

        state = h.check("generate_outline() generates an outline", lambda: service.generate_outline(ctx, state))
        if state is None:
            return h.summary()
        h.assert_that(
            "Stage enters awaiting confirmation",
            lambda: _eq(state.current_stage, ReviewStage.AWAITING_OUTLINE_CONFIRM),
        )

        row = review_repository.get_review_record(owner_id, review_id=state.review_id)
        h.assert_that(
            "Outline is written to the database",
            lambda: _gt(len((row or {}).get("course_outline") or {}), 0),
        )
        h.assert_that(
            "Database stage field is synchronized",
            lambda: _eq((row or {}).get("current_stage"), "awaiting_outline_confirm"),
        )

        state = h.check(
            "confirm_outline() confirms the outline",
            lambda: service.confirm_outline(ctx, state, confirmed=True),
        )
        if state is None:
            return h.summary()
        h.assert_that("Stage enters exam", lambda: _eq(state.current_stage, ReviewStage.EXAM))

        # ------------------------------------------------------------------
        h.section("[Stage 3] Generate and save exam (Tests 4/5)")
        state = h.check("generate_exam() generates an exam", lambda: service.generate_exam(ctx, state))
        if state is None:
            return h.summary()

        h.assert_that("Defaults to 5 questions", lambda: _eq(len(state.exam_questions), 5))
        h.assert_that(
            "Stage enters awaiting answers", lambda: _eq(state.current_stage, ReviewStage.AWAITING_ANSWERS)
        )

        row = review_repository.get_review_record(owner_id, review_id=state.review_id)
        row = row or {}
        public_data = row.get("public_exam_data") or {}
        internal_data = row.get("internal_exam_data") or {}

        h.assert_that(
            "Public exam is persisted with 5 questions",
            lambda: _eq(len(public_data.get("questions") or []), 5),
        )
        h.assert_that(
            "Internal exam is persisted with 5 questions",
            lambda: _eq(len(internal_data.get("questions") or []), 5),
        )
        h.assert_that(
            "Public exam contains no standard_answer",
            lambda: _not_in("standard_answer", _dumps(public_data)),
        )
        h.assert_that(
            "Public exam contains no grading_rubric",
            lambda: _not_in("grading_rubric", _dumps(public_data)),
        )
        h.assert_that(
            "Every internal question has a standard_answer",
            lambda: _all_true(
                bool(q.get("standard_answer")) for q in internal_data.get("questions", [])
            ),
        )
        h.assert_that(
            "exam_questions column is synced to 5 questions",
            lambda: _eq(len(row.get("exam_questions") or []), 5),
        )

        api_payload = to_public_exam(state)
        h.assert_that(
            "Public export does not contain answers",
            lambda: _not_in("standard_answer", _dumps(api_payload)),
        )

        # ------------------------------------------------------------------
        h.section("[Stage 4] Submit answers (Test 6)")
        h.expect(
            "Submitting a non-existent question id is rejected",
            lambda: service.submit_answers(ctx, state, {"q999": "x"}),
            Exception,
        )
        state = h.check(
            "submit_answers() saves answers",
            lambda: service.submit_answers(ctx, state, SAMPLE_ANSWERS),
        )
        if state is None:
            return h.summary()
        h.assert_that("Stage enters grading", lambda: _eq(state.current_stage, ReviewStage.GRADING))

        row = review_repository.get_review_record(owner_id, review_id=state.review_id) or {}
        h.assert_that(
            "Answers are persisted",
            lambda: _eq(len(row.get("user_answers") or {}), 5),
        )

        # ------------------------------------------------------------------
        h.section("[Stage 5] Grade and save (Test 12)")
        state = h.check("grade() grades the exam", lambda: service.grade(ctx, state))
        if state is None:
            return h.summary()

        report = state.grading_results
        h.assert_that("Grading result exists", lambda: _truthy(report))
        h.assert_that("Raw total is 50", lambda: _eq(report.raw_total, 50.0))
        h.assert_that("Percent score is 72", lambda: _eq(report.percent_score, 72.0))

        row = review_repository.get_review_record(owner_id, review_id=state.review_id) or {}
        h.assert_that(
            "percent_score is persisted",
            lambda: _eq(float(row.get("percent_score") or 0), 72.0),
        )
        h.assert_that(
            "Per-question grading results are persisted",
            lambda: _eq(len(row.get("grading_results") or []), 5),
        )
        h.assert_that(
            "Weak knowledge points are persisted",
            lambda: _gt(len(row.get("weak_knowledge_points") or []), 0),
        )

        # ------------------------------------------------------------------
        h.section("[Stage 6] Study recommendations")
        state = h.check("recommend() generates recommendations", lambda: service.recommend(ctx, state))
        if state is None:
            return h.summary()
        h.assert_that("Stage is completed", lambda: _eq(state.current_stage, ReviewStage.COMPLETED))
        h.assert_that("Recommendations are non-empty", lambda: _gt(len(state.recommendations), 0))

        row = review_repository.get_review_record(owner_id, review_id=state.review_id) or {}
        h.assert_that(
            "Recommendations are persisted",
            lambda: _gt(len(row.get("recommendations") or []), 0),
        )
        h.assert_that(
            "status becomes completed",
            lambda: _eq(row.get("status"), "completed"),
        )

    finally:
        h.section("[Cleanup]")
        if uploaded_path:
            h.check("Delete Storage object", lambda: _delete_object(uploaded_path))
        if owner_id:
            h.check("Clean up test data", lambda: _cleanup(owner_id))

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
    assert owner_manager.get_owner(owner_id) is None, "owner was not cleaned up"


def _dumps(value) -> str:
    import json

    return json.dumps(value, ensure_ascii=False)


def _eq(actual, expected) -> None:
    assert actual == expected, f"Expected {expected!r}, got {actual!r}"


def _gt(actual, expected) -> None:
    assert actual > expected, f"Expected > {expected}, got {actual}"


def _truthy(value) -> None:
    assert value, f"Expected a truthy value, got {value!r}"


def _not_in(needle: str, haystack: str) -> None:
    assert needle not in haystack, f"{needle!r} should not appear"


def _all_true(values) -> None:
    assert all(values), f"Contains False: {values}"


if __name__ == "__main__":
    sys.exit(main())
