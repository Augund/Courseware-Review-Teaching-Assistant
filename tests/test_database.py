"""Phase 1 · Database acceptance tests.

Run:
    python -m tests.test_database

Coverage: connection, session CRUD, message read/write, JSONB review records, Owner isolation.
All test data hangs under a random TEST_OWNER, and only its own data is cleaned up at the end.
"""

from __future__ import annotations

import sys
import uuid
from pathlib import Path
from typing import Any, Callable

if __package__ in (None, ""):  # allow python tests/test_database.py
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from config.settings import ConfigurationError, get_settings  # noqa: E402
from database import chat_repository as chat  # noqa: E402
from database import owner_repository as owners  # noqa: E402
from database import review_repository as review  # noqa: E402
from database.supabase_client import (  # noqa: E402
    RepositoryError,
    ValidationError,
    get_supabase_client,
)

RESULTS: list[tuple[str, bool, str]] = []
TEST_OWNER = f"test-owner-{uuid.uuid4().hex[:12]}"
OTHER_OWNER = f"other-owner-{uuid.uuid4().hex[:12]}"


# ---------------------------------------------------------------------------
# Test helpers
# ---------------------------------------------------------------------------
def ok(name: str) -> None:
    RESULTS.append((name, True, ""))
    print(f"  [PASS] {name}")


def fail(name: str, detail: str) -> None:
    RESULTS.append((name, False, detail))
    print(f"  [FAIL] {name}\n         {detail}")


def check(name: str, fn: Callable[[], Any]) -> Any:
    """Run one step; any exception marks it failed and returns None."""
    try:
        value = fn()
    except Exception as exc:  # noqa: BLE001 - tests need to catch everything
        fail(name, f"{type(exc).__name__}: {exc}")
        return None
    ok(name)
    return value


def expect_raises(name: str, fn: Callable[[], Any], exc_type: type[BaseException]) -> bool:
    """Expect the given exception to be raised."""
    try:
        fn()
    except exc_type as exc:
        ok(f"{name} (raised {type(exc).__name__})")
        return True
    except Exception as exc:  # noqa: BLE001
        fail(name, f"raised an unexpected exception {type(exc).__name__}: {exc}")
        return False
    fail(name, "expected an exception, but it returned normally")
    return False


def cleanup(owner_id: str) -> None:
    """Clean up only the data produced by this test run, never touching real records."""
    client = get_supabase_client()
    # Order: leaf tables -> parent tables
    for table in (
        "review_records",
        "chat_messages",
        "uploaded_files",
        "chat_sessions",
        "devices",
        "owners",
    ):
        try:
            client.table(table).delete().eq("owner_id", owner_id).execute()
        except Exception as exc:  # noqa: BLE001
            print(f"  [WARN] failed to clean up {table}: {exc}")


# ---------------------------------------------------------------------------
# Main flow
# ---------------------------------------------------------------------------
def main() -> int:
    print("=" * 68)
    print("Phase 1 · Database acceptance tests")
    print(f"Test Owner: {TEST_OWNER}")
    print("=" * 68)

    # --- 0. Configuration and connection ---------------------------------
    print("\n[1/9] Configuration and connection")
    settings = get_settings()
    try:
        settings.assert_ready()
        ok("Configuration is complete (SUPABASE_URL / SUPABASE_KEY)")
    except ConfigurationError as exc:
        fail("Configuration is complete", str(exc))
        return _summary()

    print(f"       url={settings.supabase_url}")
    print(f"       key_role={settings.key_role}")
    if not settings.is_server_key:
        print("  [WARN] not using a service_role key; writes will likely be rejected by RLS")

    client = check(
        "Supabase connection succeeded",
        lambda: get_supabase_client().table("owners").select("id").limit(1).execute(),
    )
    if client is None:
        print("\n  Connection failed; skipping the remaining tests. Run database/schema.sql first and check the key.")
        return _summary()

    # --- 1. Prepare owner ------------------------------------------------
    print("\n[2/9] Owner")
    owner_row = check("Create test owner", lambda: owners.ensure_owner(TEST_OWNER))
    if owner_row is None:
        return _summary()
    check("ensure_owner() is idempotent (repeated calls do not error)", lambda: _assert_duplicate_blocked(TEST_OWNER))

    # --- 2. Sessions -----------------------------------------------------
    print("\n[3/9] Study sessions")
    session = check(
        "create_session()",
        lambda: chat.create_session(TEST_OWNER, title="[TEST] Phase 1 acceptance session"),
    )
    if session is None:
        cleanup(TEST_OWNER)
        return _summary()

    sessions = check("get_sessions() can read the new session", lambda: chat.get_sessions(TEST_OWNER))
    if sessions is not None:
        names = [s["id"] for s in sessions]
        if session["id"] in names:
            ok("New session appears in the list")
        else:
            fail("New session appears in the list", f"{session['id']} is not in the list")

    updated = check(
        "update_session() changes title and stage",
        lambda: chat.update_session(
            session["id"], TEST_OWNER, title="[TEST] Updated title", current_stage="outline"
        ),
    )
    if updated is not None:
        if updated["title"] == "[TEST] Updated title" and updated["current_stage"] == "outline":
            ok("Update result is correct")
        else:
            fail("Update result is correct", f"Actual: {updated}")

    get_one = check(
        "get_session() can read by id", lambda: chat.get_session(session["id"], TEST_OWNER)
    )
    if get_one is None:
        fail("get_session() returns non-null", "returned None")

    # --- 3. Owner isolation ----------------------------------------------
    print("\n[4/9] Owner isolation")
    other = check(
        "Another owner cannot read this session",
        lambda: chat.get_session(session["id"], OTHER_OWNER),
    )
    if other is None:
        ok("Isolation works: another owner sees get_session() return None")
    else:
        fail("Isolation works", f"read someone else's session: {other.get('id')}")

    check(
        "Another owner's session list is empty",
        lambda: _assert_empty(chat.get_sessions(OTHER_OWNER)),
    )
    check(
        "update_session forbids changing owner_id",
        lambda: _assert_validation(
            # Expand with ** to avoid clashing with the positional owner_id argument (otherwise TypeError first)
            lambda: chat.update_session(session["id"], TEST_OWNER, **{"owner_id": "hacked"})
        ),
    )

    # --- 4. Messages -----------------------------------------------------
    print("\n[5/9] Chat messages")
    msg1 = check(
        "save_message() saves a user message",
        lambda: chat.save_message(TEST_OWNER, session["id"], "user", "What is chapter 1 about?"),
    )
    msg2 = check(
        "save_message() saves an assistant message",
        lambda: chat.save_message(
            TEST_OWNER, session["id"], "assistant", "Chapter 1 covered process scheduling.", "text"
        ),
    )
    if msg1 and msg2:
        messages = check(
            "get_messages() returns in chronological order",
            lambda: chat.get_messages(session["id"], TEST_OWNER),
        )
        if messages is not None:
            if len(messages) >= 2 and messages[0]["role"] == "user":
                ok(f"Message order is correct ({len(messages)} messages)")
            else:
                fail("Message order is correct", f"Actual roles={[m['role'] for m in messages]}")

    check(
        "An invalid role is rejected",
        lambda: _assert_validation(
            lambda: chat.save_message(TEST_OWNER, session["id"], "hacker", "x")
        ),
    )
    check(
        "Writing a message into another owner's session is rejected",
        lambda: _assert_not_found(
            lambda: chat.save_message(OTHER_OWNER, session["id"], "user", "unauthorized")
        ),
    )

    # --- 5. JSONB review records -----------------------------------------
    print("\n[6/9] JSONB review records")
    outline = {
        "title": "Operating Systems Chapter 1",
        "knowledge_points": [
            {"name": "Processes and Threads", "importance": "high"},
            {"name": "Scheduling Algorithms", "importance": "medium"},
        ],
    }
    questions = [
        {"id": "q1", "type": "single", "stem": "Which is not a process state?", "options": ["Ready", "Running", "Blocked", "Compiling"]}
    ]
    answers = [{"id": "q1", "answer": "Compiling"}]
    rubrics = [{"id": "q1", "points": 10, "criteria": "10 marks for the correct option"}]
    user_answers = [{"id": "q1", "answer": "Compiling", "spent_seconds": 42}]
    grading = [{"id": "q1", "score": 10, "feedback": "Correct"}]
    weak = ["Scheduling Algorithms"]

    record = check(
        "save_review_record() writes JSONB",
        lambda: review.save_review_record(
            TEST_OWNER,
            session["id"],
            course_outline=outline,
            exam_questions=questions,
            standard_answers=answers,
            grading_rubrics=rubrics,
            user_answers=user_answers,
            grading_results=grading,
            weak_knowledge_points=weak,
            total_score=88.5,
            status="graded",
        ),
    )
    if record is None:
        cleanup(TEST_OWNER)
        return _summary()

    fetched = check(
        "get_review_record() reads the record back",
        lambda: review.get_review_record(TEST_OWNER, review_id=record["id"]),
    )
    if fetched is not None:
        if fetched["course_outline"] == outline and fetched["weak_knowledge_points"] == weak:
            ok("JSONB content is lossless (nested structure matches)")
        else:
            fail("JSONB content is lossless", f"Actual: {fetched.get('course_outline')}")
        if float(fetched["total_score"]) == 88.5:
            ok("total_score precision is correct (numeric(6,2))")
        else:
            fail("total_score precision is correct", str(fetched["total_score"]))

    updated_rec = check(
        "update_review_record() increments the update",
        lambda: review.update_review_record(
            TEST_OWNER, record["id"], total_score=91.0, status="completed"
        ),
    )
    if updated_rec is not None:
        if float(updated_rec["total_score"]) == 91.0 and updated_rec["status"] == "completed":
            ok("Update took effect")
        else:
            fail("Update took effect", str(updated_rec))

    check(
        "Another owner cannot read this review record",
        lambda: _assert_none(
            review.get_review_record(OTHER_OWNER, review_id=record["id"])
        ),
    )

    # --- 6. Soft delete ---------------------------------------------------
    print("\n[7/9] Deletion rules")
    deleted = check(
        "delete_session() soft-deletes",
        lambda: chat.delete_session(session["id"], TEST_OWNER),
    )
    if deleted:
        visible = check(
            "Default list no longer contains it after soft delete",
            lambda: chat.get_sessions(TEST_OWNER),
        )
        if visible is not None:
            if session["id"] not in [s["id"] for s in visible]:
                ok("Soft delete hides it from the default list")
            else:
                fail("Soft delete hides it from the default list", "still visible")
        check(
            "Still explicitly readable after soft delete",
            lambda: _assert_status(
                chat.get_session(session["id"], TEST_OWNER, include_deleted=True),
                "deleted",
            ),
        )

    # --- 7. Cleanup ------------------------------------------------------
    print("\n[8/9] Clean up test data")
    check("Delete all data for this test owner", lambda: _cleanup_and_verify(TEST_OWNER))
    check(
        "Confirm the test session is gone",
        lambda: _assert_none(
            chat.get_session(session["id"], TEST_OWNER, include_deleted=True)
        ),
    )

    return _summary()


# ---------------------------------------------------------------------------
# Assertion helpers
# ---------------------------------------------------------------------------
def _assert_duplicate_blocked(owner_id: str) -> None:
    owners.ensure_owner(owner_id)  # the second call should hit the exists branch and not error


def _assert_empty(rows: list[dict[str, Any]]) -> None:
    assert rows == [], f"Expected an empty list, got {len(rows)} rows"


def _assert_none(value: Any) -> None:
    assert value is None, f"Expected None, got {value!r}"


def _assert_status(row: dict[str, Any] | None, expected: str) -> None:
    assert row is not None, "Expected a record, got None"
    assert row["status"] == expected, f"Expected status={expected}, got {row['status']}"


def _assert_validation(fn: Callable[[], Any]) -> None:
    try:
        fn()
    except ValidationError:
        return
    raise AssertionError("Expected ValidationError, but none was raised")


def _assert_not_found(fn: Callable[[], Any]) -> None:
    from database.supabase_client import NotFoundError

    try:
        fn()
    except NotFoundError:
        return
    raise AssertionError("Expected NotFoundError, but none was raised")


def _cleanup_and_verify(owner_id: str) -> None:
    cleanup(owner_id)
    row = owners.get_owner(owner_id)
    assert row is None, f"owner was not cleaned up: {row}"


# ---------------------------------------------------------------------------
# Summary
# ---------------------------------------------------------------------------
def _summary() -> int:
    total = len(RESULTS)
    passed = sum(1 for _, ok_, _ in RESULTS if ok_)
    failed = total - passed

    print("\n" + "=" * 68)
    print(f"Result: {passed}/{total} passed, {failed} failed")
    if failed:
        print("\nFailures:")
        for name, ok_, detail in RESULTS:
            if not ok_:
                print(f"  - {name}: {detail}")
    print("=" * 68)
    return 0 if failed == 0 and total > 0 else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except RepositoryError as exc:
        print(f"\n[FATAL] Database access failed: {exc}")
        sys.exit(2)
