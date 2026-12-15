"""Phase 2 · Device revocation tests.

Run: python -m tests.test_device_revocation

Acceptance scenarios:
  Test 6  After revoking the phone Token, the phone can no longer read data
  Extra  Revocation idempotency, cross-owner revocation rejected, re-bind after revocation, unbind current device
"""

from __future__ import annotations

import sys
import uuid
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from auth import device_auth, owner_manager  # noqa: E402
from auth.guards import require_session  # noqa: E402
from auth.models import DeviceRevokedError, InvalidDeviceTokenError  # noqa: E402
from database import chat_repository, device_repository  # noqa: E402
from database.supabase_client import NotFoundError  # noqa: E402
from tests.harness import Harness, cleanup_owner, require_stage2_schema  # noqa: E402


def main() -> int:
    h = Harness("Phase 2 · Device revocation")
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
        laptop = h.check("A binds a laptop", lambda: device_auth.bind_device(key_a, "Laptop"))
        phone = h.check("A binds a phone", lambda: device_auth.bind_device(key_a, "Phone"))
        tablet = h.check("A binds a tablet", lambda: device_auth.bind_device(key_a, "Tablet"))
        pc_b = h.check("B binds its own PC", lambda: device_auth.bind_device(key_b, "B-PC"))
        if not all([laptop, phone, tablet, pc_b]):
            return h.summary()

        ctx_laptop = h.check(
            "Laptop identity resolves successfully", lambda: device_auth.verify_device(laptop.device_token)
        )
        ctx_b = h.check("B identity resolves successfully", lambda: device_auth.verify_device(pc_b.device_token))
        if ctx_laptop is None or ctx_b is None:
            return h.summary()

        session = chat_repository.create_session(owner_a_id, title="Revocation test session")

        # ------------------------------------------------------------------
        h.section("[Test 6] Revoke the phone")
        h.check(
            "Laptop revokes the phone device",
            lambda: device_auth.revoke_device(ctx_laptop, phone.device_id),
        )
        h.expect(
            "Phone Token is invalid immediately (DeviceRevokedError)",
            lambda: device_auth.verify_device(phone.device_token),
            DeviceRevokedError,
        )
        h.expect(
            "Phone can no longer read the session (ownership check fails)",
            lambda: require_session(session["id"], device_auth.verify_device(phone.device_token)),
            DeviceRevokedError,
        )
        h.check(
            "Laptop is unaffected",
            lambda: _assert_ok(device_auth.verify_device(laptop.device_token)),
        )
        h.check(
            "Tablet is unaffected",
            lambda: _assert_ok(device_auth.verify_device(tablet.device_token)),
        )
        h.check(
            "Laptop can still read the session",
            lambda: require_session(session["id"], ctx_laptop),
        )

        revoked_row = h.check(
            "The device list shows revoked_at",
            lambda: _find_device(owner_a_id, phone.device_id),
        )
        if revoked_row is not None:
            h.assert_that(
                "revoked_at is written",
                lambda: _assert_true(bool(revoked_row.get("revoked_at"))),
            )

        # ------------------------------------------------------------------
        h.section("[Additional] Revocation idempotency and boundaries")
        h.check(
            "Revoking the same device twice does not error",
            lambda: device_auth.revoke_device(ctx_laptop, phone.device_id),
        )
        h.expect(
            "Revoking a non-existent device is rejected",
            lambda: device_auth.revoke_device(ctx_laptop, str(uuid.uuid4())),
            NotFoundError,
        )
        h.expect(
            "B cannot revoke an A device",
            lambda: device_auth.revoke_device(ctx_b, laptop.device_id),
            NotFoundError,
        )
        h.check(
            "After the unauthorized revoke attempt, A laptop is still valid",
            lambda: _assert_ok(device_auth.verify_device(laptop.device_token)),
        )

        # ------------------------------------------------------------------
        h.section("[Additional] Re-bind after revocation")
        rebind = h.check(
            "The revoked phone re-binds successfully with the Owner Key",
            lambda: device_auth.bind_device(key_a, "Phone (re-bound)"),
        )
        if rebind is not None:
            h.assert_that(
                "Re-binding generates a new device_id",
                lambda: _assert_true(rebind.device_id != phone.device_id),
            )
            h.expect(
                "Old Token is still invalid",
                lambda: device_auth.verify_device(phone.device_token),
                DeviceRevokedError,
            )
            h.check(
                "New Token works",
                lambda: _assert_ok(device_auth.verify_device(rebind.device_token)),
            )

        # ------------------------------------------------------------------
        h.section("[Additional] Unbind current device")
        ctx_new_phone = device_auth.verify_device(rebind.device_token)
        h.check(
            "Unbind the current device",
            lambda: _assert_true(device_auth.unbind_current_device(ctx_new_phone)),
        )
        h.expect(
            "After unbinding, that device Token is invalid",
            lambda: device_auth.verify_device(rebind.device_token),
            DeviceRevokedError,
        )

        # ------------------------------------------------------------------
        h.section("[Additional] Invalid Token")
        h.expect(
            "A random-string Token is rejected",
            lambda: device_auth.verify_device("dt_" + "a" * 43),
            InvalidDeviceTokenError,
        )
        h.expect(
            "A malformed Token is rejected",
            lambda: device_auth.verify_device("abc"),
            InvalidDeviceTokenError,
        )

        # ------------------------------------------------------------------
        h.section("[Additional] Batch revocation")
        count = h.check(
            "revoke_all_devices revokes the remaining devices",
            lambda: device_repository.revoke_all_devices(owner_a_id),
        )
        if count is not None:
            h.assert_that("At least 1 device revoked", lambda: _assert_true(count >= 1))
            h.expect(
                "The laptop goes offline too",
                lambda: device_auth.verify_device(laptop.device_token),
                DeviceRevokedError,
            )

    finally:
        h.section("[Cleanup]")
        h.check("Clean up Owner A", lambda: _cleanup(owner_a_id))
        h.check("Clean up Owner B", lambda: _cleanup(owner_b_id))

    return h.summary()


# ---------------------------------------------------------------------------
# Assertion helpers
# ---------------------------------------------------------------------------
def _assert_true(value: object) -> None:
    assert bool(value), f"Expected True, got {value!r}"


def _assert_ok(ctx: object) -> None:
    assert ctx is not None, "Expected a valid OwnerContext"


def _find_device(owner_id: str, device_id: str) -> dict | None:
    for row in device_repository.list_devices(owner_id):
        if row["id"] == device_id:
            return row
    return None


def _cleanup(owner_id: str) -> None:
    cleanup_owner(owner_id)
    assert owner_manager.get_owner(owner_id) is None, "owner was not cleaned up"


if __name__ == "__main__":
    sys.exit(main())
