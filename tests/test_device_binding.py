"""Phase 2 · Device binding and cross-device sharing tests.

Run: python -m tests.test_device_binding

Acceptance scenarios:
  Test 1  First desktop bind
  Test 2  First phone bind (same Owner Key)
  Test 3  Both devices get exactly the same owner_id
  Test 4  Desktop creates a session; phone can read it
  Test 5  Phone writes a message; desktop can read it
  Test 7  Binding with a wrong Owner Key fails
  Test 9  Still recognized after refresh (re-resolve with the same Token)
  Test 10 No plaintext device Token in the database
"""

from __future__ import annotations

import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from auth import device_auth, owner_manager  # noqa: E402
from auth.guards import require_session  # noqa: E402
from auth.models import InvalidOwnerKeyError  # noqa: E402
from auth.tokens import generate_owner_key, looks_like_device_token  # noqa: E402
from database import chat_repository, device_repository  # noqa: E402
from database.supabase_client import ValidationError  # noqa: E402
from tests.harness import Harness, cleanup_owner, require_stage2_schema  # noqa: E402

PC_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/120"
PHONE_UA = "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) Mobile/15E148"


def main() -> int:
    h = Harness("Phase 2 · Device binding and cross-device sharing")
    if not require_stage2_schema():
        return 2

    pair = h.check("Create a test Owner", lambda: owner_manager.create_owner())
    if pair is None:
        return h.summary()

    owner, owner_key = pair
    owner_id = owner["owner_id"]

    try:
        # ------------------------------------------------------------------
        h.section("[Test 1] First desktop bind")
        pc = h.check(
            "Desktop binds successfully with Owner Key",
            lambda: device_auth.bind_device(owner_key, "My Laptop", user_agent=PC_UA),
        )

        # ------------------------------------------------------------------
        h.section("[Test 2] First phone bind (same Owner Key)")
        phone = h.check(
            "Phone binds successfully with the same Owner Key",
            lambda: device_auth.bind_device(owner_key, "My Phone", user_agent=PHONE_UA),
        )

        if pc is None or phone is None:
            return h.summary()

        # ------------------------------------------------------------------
        h.section("[Test 3] Unified Owner ID")
        h.assert_that(
            "Desktop and phone owner_id are exactly the same",
            lambda: _assert_equal(pc.owner_id, phone.owner_id),
        )
        h.assert_that(
            "owner_id equals the owner created at initialization",
            lambda: _assert_equal(pc.owner_id, owner_id),
        )
        h.assert_that(
            "The two devices have different device_id values",
            lambda: _assert_true(pc.device_id != phone.device_id),
        )
        h.assert_that(
            "The two devices have different Tokens",
            lambda: _assert_true(pc.device_token != phone.device_token),
        )

        rows = h.check("devices table returns two devices", lambda: device_repository.list_devices(owner_id))
        if rows is not None:
            h.assert_that("Device count is 2", lambda: _assert_equal(len(rows), 2))
            names = sorted(row["device_name"] for row in rows)
            h.assert_that(
                "Device name is saved correctly",
                lambda: _assert_equal(names, ["My Laptop", "My Phone"]),
            )
            h.assert_that(
                "User-Agent is saved",
                lambda: _assert_true(any((row.get("user_agent") or "").startswith("Mozilla") for row in rows)),
            )
            h.assert_that(
                "The list contains no plaintext Token",
                lambda: _assert_no_plaintext(rows, [pc.device_token, phone.device_token]),
            )

        # ------------------------------------------------------------------
        h.section("[Test 4] Desktop creates a session; phone can read it")
        session = h.check(
            "Desktop creates a study session",
            lambda: chat_repository.create_session(owner_id, title="Session from desktop"),
        )
        phone_ctx = h.check(
            "Phone resolves identity with its device Token",
            lambda: device_auth.verify_device(phone.device_token),
        )
        if session and phone_ctx:
            h.check(
                "Phone reads the session through the ownership check",
                lambda: require_session(session["id"], phone_ctx),
            )
            h.check(
                "Phone sees the desktop-created session in the session list",
                lambda: _assert_session_visible(session["id"], phone_ctx.owner_id),
            )

        # ------------------------------------------------------------------
        h.section("[Test 5] Phone writes a message; desktop can read it")
        if session and phone_ctx:
            h.check(
                "Phone saves a message",
                lambda: chat_repository.save_message(
                    phone_ctx.owner_id, session["id"], "user", "This is my answer submitted from the phone"
                ),
            )
            pc_ctx = h.check(
                "Desktop resolves identity with its device Token",
                lambda: device_auth.verify_device(pc.device_token),
            )
            if pc_ctx:
                h.check(
                    "Desktop reads the message written by the phone",
                    lambda: _assert_message_visible(session["id"], pc_ctx.owner_id, "submitted from the phone"),
                )

        # ------------------------------------------------------------------
        h.section("[Test 9] Refresh recovery (re-resolve with the same Token)")
        again = h.check(
            "Desktop is still recognized after refresh with the Token in the Cookie",
            lambda: device_auth.verify_device(pc.device_token),
        )
        if again is not None:
            h.assert_that(
                "Same device before and after refresh",
                lambda: _assert_equal(again.device_id, pc.device_id),
            )
            h.assert_that(
                "Same owner before and after refresh",
                lambda: _assert_equal(again.owner_id, owner_id),
            )

        # ------------------------------------------------------------------
        h.section("[Test 7] Wrong Owner Key")
        h.expect(
            "Binding with a wrong Key fails",
            lambda: device_auth.bind_device(generate_owner_key(), "Evil Phone"),
            InvalidOwnerKeyError,
        )
        h.expect(
            "Binding with a malformed Key fails",
            lambda: device_auth.bind_device("123456", "Evil Phone"),
            InvalidOwnerKeyError,
        )
        h.expect(
            "Binding with an empty Key fails",
            lambda: device_auth.bind_device("", "Evil Phone"),
            InvalidOwnerKeyError,
        )
        h.expect(
            "Empty device name is rejected",
            lambda: device_auth.bind_device(owner_key, "   "),
            ValidationError,
        )
        h.expect(
            "Overlong device name is rejected",
            lambda: device_auth.bind_device(owner_key, "x" * 101),
            ValidationError,
        )

        # ------------------------------------------------------------------
        h.section("[Test 10] Token security")
        h.assert_that(
            "Device Token format is valid (dt_ prefix)",
            lambda: _assert_true(looks_like_device_token(pc.device_token)),
        )
        h.assert_that(
            "Token is long enough (>= 40 chars)",
            lambda: _assert_true(len(pc.device_token) >= 40),
        )
        fresh = device_repository.list_devices(owner_id)
        h.assert_that(
            "Full-table scan finds no plaintext Token",
            lambda: _assert_no_plaintext(fresh, [pc.device_token, phone.device_token]),
        )
        h.assert_that(
            "All device_token_hash values are 64 hex characters",
            lambda: _assert_all_hashes(fresh),
        )

        # ------------------------------------------------------------------
        h.section("[Additional] Device list sanitization")
        devices_view = h.check(
            "get_bound_devices() returns a sanitized view",
            lambda: device_auth.get_bound_devices(
                device_auth.verify_device(pc.device_token)
            ),
        )
        if devices_view is not None:
            h.assert_that(
                "The view has no device_token_hash field",
                lambda: _assert_true(all("device_token_hash" not in d for d in devices_view)),
            )

    finally:
        h.section("[Cleanup]")
        h.check("Delete test data", lambda: _cleanup(owner_id))

    return h.summary()


# ---------------------------------------------------------------------------
# Assertion helpers
# ---------------------------------------------------------------------------
def _assert_true(value: object) -> None:
    assert bool(value), f"Expected True, got {value!r}"


def _assert_equal(actual: object, expected: object) -> None:
    assert actual == expected, f"Expected {expected!r}, got {actual!r}"


def _assert_no_plaintext(rows: list[dict], tokens: list[str]) -> None:
    for row in rows:
        serialized = str(row)
        for token in tokens:
            assert token not in serialized, "A plaintext Token appeared in the database row!"
        assert row.get("device_token_hash") not in tokens, "The hash field is a plaintext Token!"


def _assert_all_hashes(rows: list[dict]) -> None:
    for row in rows:
        value = str(row.get("device_token_hash") or "")
        assert len(value) == 64, f"Wrong hash length: {len(value)}"
        assert all(c in "0123456789abcdef" for c in value), "Hash contains non-hex characters"


def _assert_session_visible(session_id: str, owner_id: str) -> None:
    sessions = chat_repository.get_sessions(owner_id, limit=50)
    assert any(s["id"] == session_id for s in sessions), "Session did not appear in the list"


def _assert_message_visible(session_id: str, owner_id: str, keyword: str) -> None:
    messages = chat_repository.get_messages(session_id, owner_id, limit=50)
    assert any(keyword in m["content"] for m in messages), f"No message containing {keyword!r} was found"


def _cleanup(owner_id: str) -> None:
    cleanup_owner(owner_id)
    assert owner_manager.get_owner(owner_id) is None, "owner was not cleaned up"


if __name__ == "__main__":
    sys.exit(main())
