"""Phase 3 · Flow recovery and session isolation tests.

Run: python -m tests.test_flow_recovery

Coverage:
  Test 13 Recovers an unfinished quiz from the database
  Test 14 Data of different sessions is isolated
  Extra   CrewAI Flow stage advance + flow_states persistence + cross-Owner rejection
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# A writable data directory must be set before importing crewai (required in containers / restricted environments)
os.environ.setdefault("CREWAI_DATA_DIR", str(Path.cwd() / ".crewai-data"))

from auth import device_auth, owner_manager  # noqa: E402
from auth.models import OwnerContext, PermissionDeniedError  # noqa: E402
from database import chat_repository, review_repository  # noqa: E402
from database.supabase_client import get_supabase_client  # noqa: E402
from models.flow_state import ReviewStage  # noqa: E402
from services.review_service import ReviewService  # noqa: E402
from tests.fakes import SAMPLE_ANSWERS, SAMPLE_TEXT, make_service  # noqa: E402
from tests.harness import Harness, cleanup_owner, require_stage3_schema  # noqa: E402


def main() -> int:
    h = Harness("Phase 3 · Flow recovery and session isolation")
    if not require_stage3_schema():
        return 2

    owner_ids: list[str] = []
    ctx: OwnerContext | None = None
    other_ctx: OwnerContext | None = None

    try:
        # ------------------------------------------------------------------
        h.section("[Setup] Two Owners, two sessions")
        ctx, owner_a, token_a = h.check("Create Owner A + device", _make_ctx)
        if ctx is None:
            return h.summary()
        owner_ids.append(owner_a)

        other_ctx, owner_b, _ = h.check("Create Owner B + device", _make_ctx)
        if other_ctx is None:
            return h.summary()
        owner_ids.append(owner_b)

        session_1 = chat_repository.create_session(owner_a, title="[TEST] Session 1")
        session_2 = chat_repository.create_session(owner_a, title="[TEST] Session 2")

        service = make_service()

        # ------------------------------------------------------------------
        h.section("[Test 13] Interrupt after exam generation, then recover from the database")
        state_1 = service.start(ctx, session_1["id"])
        state_1 = _seed_text(service, ctx, state_1)          # Skip Storage, supply the text directly
        state_1 = service.generate_outline(ctx, state_1)
        state_1 = service.confirm_outline(ctx, state_1, confirmed=True)
        state_1 = service.generate_exam(ctx, state_1)

        h.assert_that(
            "Stops at awaiting answers after exam generation", lambda: _eq(state_1.current_stage, ReviewStage.AWAITING_ANSWERS)
        )
        question_ids = [q.question_id for q in state_1.exam_questions]
        h.assert_that("5 questions before recovery", lambda: _eq(len(question_ids), 5))
        print(f"       review_id={state_1.review_id} questions={question_ids}")

        # -- Simulate a Cloud restart: a brand-new service instance with no in-memory state --
        fresh_service = make_service()
        resumed = h.check(
            "New instance resume() recovers from the database",
            lambda: fresh_service.resume(ctx, state_1.review_id),
        )
        if resumed is None:
            return h.summary()

        h.assert_that(
            "Stage is correct after recovery",
            lambda: _eq(resumed["current_stage"], ReviewStage.AWAITING_ANSWERS.value),
        )
        h.assert_that("Still 5 questions after recovery", lambda: _eq(resumed["question_count"], 5))
        h.assert_that("Unanswered after recovery", lambda: _eq(resumed["answered_count"], 0))
        h.assert_that(
            "Question ids are identical after recovery",
            lambda: _eq([q.question_id for q in resumed["state"].exam_questions], question_ids),
        )
        h.assert_that(
            "Standard answers still exist after recovery (internal exam not lost)",
            lambda: _eq(
                resumed["state"].internal_exam_data.by_id(question_ids[0]).standard_answer,
                state_1.internal_exam_data.by_id(question_ids[0]).standard_answer,
            ),
        )
        h.assert_that(
            "Outline still exists after recovery",
            lambda: _gt(len(resumed["state"].course_outline.all_topics()), 0),
        )

        # ------------------------------------------------------------------
        h.section("[Test 13-cont.] Continue answering after switching device (refresh)")
        refreshed_ctx = h.check(
            "Re-resolve identity with the same device Token (simulate browser refresh)",
            lambda: device_auth.verify_device(token_a),
        )
        resumed_state = resumed["state"]
        resumed_state = h.check(
            "Submit answers",
            lambda: fresh_service.submit_answers(refreshed_ctx, resumed_state, SAMPLE_ANSWERS),
        )
        if resumed_state is None:
            return h.summary()

        resumed_state = h.check(
            "Grade",
            lambda: fresh_service.grade(refreshed_ctx, resumed_state),
        )
        if resumed_state is None:
            return h.summary()
        h.assert_that(
            "Percent score is still 72", lambda: _eq(resumed_state.grading_results.percent_score, 72.0)
        )

        # Another brand-new instance, confirming grading results are also persisted
        again = make_service().load(ctx, state_1.review_id)
        h.assert_that(
            "Grading results still exist after reload",
            lambda: _eq(again.grading_results.percent_score, 72.0),
        )
        h.assert_that(
            "Answers still exist after reload", lambda: _eq(len(again.user_answers), 5)
        )

        # ------------------------------------------------------------------
        h.section("[Test 14] Different sessions are isolated")
        state_2 = make_service().start(ctx, session_2["id"])
        state_2 = _seed_text(service, ctx, state_2)
        state_2 = service.generate_outline(ctx, state_2)
        state_2 = service.confirm_outline(ctx, state_2, confirmed=True)
        state_2 = service.generate_exam(ctx, state_2)

        h.assert_that(
            "The two sessions have different review_id values",
            lambda: _neq(state_1.review_id, state_2.review_id),
        )
        h.assert_that(
            "Session 2 answers are still empty (not polluted by session 1)",
            lambda: _eq(len(state_2.user_answers), 0),
        )
        h.assert_that(
            "Session 1 still has 5 answers",
            lambda: _eq(len(make_service().load(ctx, state_1.review_id).user_answers), 5),
        )
        h.assert_that(
            "Session 1 question snapshot is unchanged",
            lambda: _eq(
                [q.question for q in make_service().load(ctx, state_1.review_id).exam_questions],
                [q.question for q in state_1.exam_questions],
            ),
        )

        # ------------------------------------------------------------------
        h.section("[Extra] Retake creates a new record; the old exam is kept")
        old_review = state_1.review_id
        old_questions = [
            q.question for q in make_service().load(ctx, old_review).exam_questions
        ]
        retaken = h.check(
            "retake() creates a new quiz record",
            lambda: service.retake(ctx, state_1),
        )
        if retaken is not None:
            h.assert_that(
                "review_id changes after retake", lambda: _neq(retaken.review_id, old_review)
            )
            h.assert_that(
                "Old record questions were not overwritten",
                lambda: _eq(
                    [q.question for q in make_service().load(ctx, old_review).exam_questions],
                    old_questions,
                ),
            )
            h.assert_that(
                "Old record grading results were not overwritten",
                lambda: _eq(
                    make_service().load(ctx, old_review).grading_results.percent_score,
                    72.0,
                ),
            )
            h.assert_that(
                "find_latest_for_session points to the new record",
                lambda: _eq(
                    service.find_latest_for_session(ctx, session_1["id"]).review_id,
                    retaken.review_id,
                ),
            )

        # find_latest_for_session must also return each session's own record
        latest_1 = service.find_latest_for_session(ctx, session_1["id"])
        latest_2 = service.find_latest_for_session(ctx, session_2["id"])
        h.assert_that(
            "Each session recovers its own review",
            lambda: _eq(
                (latest_1.review_id, latest_2.review_id),
                (retaken.review_id if retaken else None, state_2.review_id),
            ),
        )

        record_2 = review_repository.get_review_record(owner_a, review_id=state_2.review_id) or {}
        h.assert_that(
            "Session 2 database stage is independent",
            lambda: _eq(record_2.get("current_stage"), "awaiting_answers"),
        )

        # ------------------------------------------------------------------
        h.section("[Extra] Cross-Owner rejection")
        h.expect(
            "Owner B cannot load another Owner review",
            lambda: make_service().load(other_ctx, state_1.review_id),
            PermissionDeniedError,
        )

        # ------------------------------------------------------------------
        h.section("[Extra] CrewAI Flow advance and flow_states persistence")
        try:
            from flows.review_flow import advance

            advanced = h.check(
                "Flow advances from awaiting_answers to grading",
                lambda: advance(
                    ctx,
                    state_2.review_id,
                    service=service,
                    answers=SAMPLE_ANSWERS,
                ),
            )
            if advanced is not None:
                h.assert_that(
                    "Stage is grading or later after Flow advance",
                    lambda: _in(
                        advanced.current_stage,
                        {ReviewStage.GRADING, ReviewStage.RECOMMENDATION, ReviewStage.COMPLETED},
                    ),
                )

            rows = (
                get_supabase_client()
                .table("flow_states")
                .select("flow_uuid, method_name")
                .eq("owner_id", owner_a)
                .execute()
                .data
            )
            h.assert_that("flow_states has rows", lambda: _gt(len(rows), 0))
            print(f"       flow_states rows={len(rows)}")

        except ImportError as exc:  # pragma: no cover
            h.skip("CrewAI Flow test", f"crewai is not installed: {exc}")

    finally:
        h.section("[Cleanup]")
        h.check("Clean up test data", lambda: _cleanup(owner_ids))

    return h.summary()


# ---------------------------------------------------------------------------
def _make_ctx() -> tuple[OwnerContext, str, str]:
    """Create Owner + device, returning (context, owner_id, device Token)."""
    owner, key = owner_manager.create_owner()
    bind = device_auth.bind_device(key, "Recovery Test Device")
    ctx = device_auth.verify_device(bind.device_token)
    return ctx, owner["owner_id"], bind.device_token


def _seed_text(service: ReviewService, ctx: OwnerContext, state):
    """Skip Storage and put the courseware text straight into state (to quickly build a scenario)."""
    state.extracted_text = SAMPLE_TEXT
    state.source_filename = "demo.md"
    state.current_stage = ReviewStage.OUTLINE
    return service.save(ctx, state)


def _cleanup(owner_ids: list[str]) -> None:
    for owner_id in owner_ids:
        cleanup_owner(owner_id)
        assert owner_manager.get_owner(owner_id) is None, f"owner {owner_id} was not cleaned up"


def _eq(actual, expected) -> None:
    assert actual == expected, f"Expected {expected!r}, got {actual!r}"


def _neq(a, b) -> None:
    assert a != b, f"Values should differ: {a!r}"


def _gt(actual, expected) -> None:
    assert actual > expected, f"Expected > {expected}, got {actual}"


def _in(value, allowed) -> None:
    assert value in allowed, f"{value} is not in {allowed}"


if __name__ == "__main__":
    sys.exit(main())
