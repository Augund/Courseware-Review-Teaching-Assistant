"""Phase 2 · Data isolation tests.

Run: python -m tests.test_data_isolation

Acceptance scenarios:
  Test 8  Resource overreach: using a session_id / file_id / review_id not belonging to the current Owner must be rejected
  Extra  Unauthenticated context, storage path overreach, front-end-forged owner_id
"""

from __future__ import annotations

import sys
import uuid
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from auth import device_auth, owner_manager  # noqa: E402
from auth.guards import (  # noqa: E402
    reject_foreign_owner,
    require_file,
    require_review,
    require_session,
    require_storage_path,
)
from auth.models import (  # noqa: E402
    AuthRequiredError,
    OwnerContext,
    PermissionDeniedError,
)
from database import chat_repository, file_repository, review_repository  # noqa: E402
from tests.harness import Harness, cleanup_owner, require_stage2_schema  # noqa: E402


def main() -> int:
    h = Harness("Phase 2 · Data isolation")
    if not require_stage2_schema():
        return 2

    pair_a = h.check("Create Owner A", lambda: owner_manager.create_owner())
    pair_b = h.check("Create Owner B", lambda: owner_manager.create_owner())
    if pair_a is None or pair_b is None:
        return h.summary()

    owner_a, key_a = pair_a
    owner_b, key_b = pair_b
    owner_a_id = owner_a["owner_id"]
    owner_b_id = owner_b["owner_id"]

    try:
        # ------------------------------------------------------------------
        h.section("[Setup] Devices and A resources")
        device_a1 = h.check("A binds device 1", lambda: device_auth.bind_device(key_a, "A-Laptop"))
        device_a2 = h.check("A binds device 2", lambda: device_auth.bind_device(key_a, "A-Phone"))
        device_b = h.check("B binds a device", lambda: device_auth.bind_device(key_b, "B-PC"))
        if not all([device_a1, device_a2, device_b]):
            return h.summary()

        ctx_a = device_auth.verify_device(device_a1.device_token)
        ctx_a2 = device_auth.verify_device(device_a2.device_token)
        ctx_b = device_auth.verify_device(device_b.device_token)

        session_a = h.check(
            "A creates a session", lambda: chat_repository.create_session(owner_a_id, title="A private session")
        )
        if session_a is None:
            return h.summary()

        chat_repository.save_message(owner_a_id, session_a["id"], "user", "A private content")

        storage_path = f"{owner_a_id}/{session_a['id']}/secret.pdf"
        file_a = h.check(
            "A creates file metadata",
            lambda: file_repository.create_file_record(
                owner_a_id,
                "secret.pdf",
                storage_path,
                "pdf",
                1024,
                session_id=session_a["id"],
            ),
        )
        review_a = h.check(
            "A creates a review record",
            lambda: review_repository.save_review_record(
                owner_a_id, session_a["id"], course_outline={"points": ["A exam point"]}
            ),
        )
        if file_a is None or review_a is None:
            return h.summary()

        # ------------------------------------------------------------------
        h.section("[Test 8] Accessing A resources with B device identity")
        h.expect(
            "B context is denied reading A session",
            lambda: require_session(session_a["id"], ctx_b),
            PermissionDeniedError,
        )
        h.expect(
            "B context is denied reading A file",
            lambda: require_file(file_a["id"], ctx_b),
            PermissionDeniedError,
        )
        h.expect(
            "B context is denied reading A review record",
            lambda: require_review(review_a["id"], ctx_b),
            PermissionDeniedError,
        )
        h.expect(
            "B context is denied accessing A storage path",
            lambda: require_storage_path(storage_path, ctx_b),
            PermissionDeniedError,
        )

        # ------------------------------------------------------------------
        h.section("[Test 8-extra] Front-end-forged owner_id is ineffective")
        h.expect(
            "Front end passing A owner_id is rejected",
            lambda: reject_foreign_owner(owner_a_id, ctx_b),
            PermissionDeniedError,
        )
        h.check(
            "Works when owner_id is not passed (decided server-side)",
            lambda: reject_foreign_owner(None, ctx_b),
        )
        h.assert_that(
            "B cannot query data with A session_id + its own owner_id",
            lambda: _assert_none(
                chat_repository.get_session(session_a["id"], owner_b_id, include_deleted=True)
            ),
        )
        h.assert_that(
            "B cannot read A messages",
            lambda: _assert_equal(
                chat_repository.get_messages(session_a["id"], owner_b_id), []
            ),
        )
        h.assert_that(
            "B cannot query metadata with A file_id",
            lambda: _assert_none(file_repository.get_file_metadata(file_a["id"], owner_b_id)),
        )
        h.assert_that(
            "B cannot query the review record with A review_id",
            lambda: _assert_none(
                review_repository.get_review_record(owner_b_id, review_id=review_a["id"])
            ),
        )

        # ------------------------------------------------------------------
        h.section("[Additional] Storage path traversal")
        h.expect(
            "A path containing ../ is rejected",
            lambda: require_storage_path("../etc/passwd", ctx_a),
            PermissionDeniedError,
        )
        h.expect(
            "An absolute path is rejected",
            lambda: require_storage_path("/etc/passwd", ctx_a),
            PermissionDeniedError,
        )
        h.check(
            "A own path passes",
            lambda: require_storage_path(storage_path, ctx_a),
        )

        # ------------------------------------------------------------------
        h.section("[Additional] Unauthenticated context")
        anonymous = OwnerContext(owner_id=owner_a_id)  # has owner_id but no device
        h.expect(
            "Holding only owner_id cannot read a session",
            lambda: require_session(session_a["id"], anonymous),
            AuthRequiredError,
        )
        h.expect(
            "Holding only owner_id cannot access a storage path",
            lambda: require_storage_path(storage_path, anonymous),
            AuthRequiredError,
        )

        # ------------------------------------------------------------------
        h.section("[Additional] Multi-device sharing within one Owner")
        h.check(
            "A device 2 can read A session",
            lambda: require_session(session_a["id"], ctx_a2),
        )
        h.check(
            "A device 2 can read A file",
            lambda: require_file(file_a["id"], ctx_a2),
        )
        h.check(
            "A device 2 can read A review record",
            lambda: require_review(review_a["id"], ctx_a2),
        )
        if ctx_a2.device_id != ctx_a.device_id:
            h.check(
                "Confirm these are two different devices",
                lambda: _assert_true(ctx_a2.device_id != ctx_a.device_id),
            )

        # ------------------------------------------------------------------
        h.section("[Additional] Cross-owner session list isolation")
        h.assert_that(
            "B session list does not contain A session",
            lambda: _assert_true(
                all(
                    s["id"] != session_a["id"]
                    for s in chat_repository.get_sessions(owner_b_id, limit=50)
                )
            ),
        )

    finally:
        h.section("[Cleanup]")
        h.check("Clean up Owner A", lambda: _cleanup(owner_a_id))
        h.check("Clean up Owner B", lambda: _cleanup(owner_b_id))

    return h.summary()


# ---------------------------------------------------------------------------
# Assertion helpers
# ---------------------------------------------------------------------------
def _assert_none(value: object) -> None:
    assert value is None, f"Expected None, got {value!r}"


def _assert_equal(actual: object, expected: object) -> None:
    assert actual == expected, f"Expected {expected!r}, got {actual!r}"


def _assert_true(value: object) -> None:
    assert bool(value), f"Expected True, got {value!r}"


def _cleanup(owner_id: str) -> None:
    cleanup_owner(owner_id)
    assert owner_manager.get_owner(owner_id) is None, "owner was not cleaned up"


if __name__ == "__main__":
    sys.exit(main())
