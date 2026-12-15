"""Phase 5 · QR-code device binding (real Supabase).

Run: python -m tests.test_qr_binding

Prerequisite: run database/migrations/0005_device_qr_binding.sql in the Supabase SQL Editor first
      If not run, this test prints a clear message and exits with code 2 (not counted as a failure).

Coverage:
  [1] Desktop creates a ticket: only the hash is in the DB; the QR code/link has no Owner Key or Device Token
  [2] Phone scans to inspect the ticket: only sanitized Owner info is exposed
  [3] Cannot claim a device without approval, nor with a wrong claim secret
  [4] Desktop approves -> phone claims an independent Device Token
  [5] The same ticket cannot be claimed twice (cannot bind a second device)
  [6] Phone and desktop Tokens differ but resolve to the same owner_id
  [7] After revoking the phone it cannot access; the desktop is unaffected; revocation invalidates tickets it initiated
  [8] Expired tickets cannot be used
  [9] Cancelled/rejected tickets cannot be used
 [10] Other Owners cannot approve/cancel/view others tickets
 [11] Refresh / reopening does not cause wrong binding
"""

from __future__ import annotations

import sys
import time
import uuid
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from auth import device_auth, owner_manager  # noqa: E402
from auth.models import (  # noqa: E402
    DeviceRevokedError,
    OwnerContext,
    PermissionDeniedError,
)
from auth.tokens import (  # noqa: E402
    generate_owner_key,
    hash_token,
    looks_like_device_token,
)
from database import device_binding_repository as tickets  # noqa: E402
from database import device_repository  # noqa: E402
from database.supabase_client import get_supabase_client  # noqa: E402
from services import device_binding_service as binding  # noqa: E402
from services.device_binding_service import BindingError  # noqa: E402
from tests.harness import Harness, cleanup_owner  # noqa: E402

BASE_URL = "https://example.streamlit.app"
PC_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/120"
PHONE_UA = "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) Mobile/15E148"


def main() -> int:
    h = Harness("Phase 5 · QR-code device binding")
    if not _require_binding_schema():
        return 2

    owner_ids: list[str] = []
    created = h.check("Create Owner A + desktop device", _make_ctx)
    if created is None:
        return h.summary()
    ctx_pc, owner_a = created
    owner_ids.append(owner_a)

    other = h.check("Create Owner B + device", _make_ctx)
    if other is None:
        _cleanup(owner_ids)
        return h.summary()
    ctx_b, owner_b = other
    owner_ids.append(owner_b)

    try:
        # ==================================================================
        h.section("[1] Desktop creates a ticket")
        handle = h.check(
            "request_ticket() creates a ticket",
            lambda: binding.request_ticket(ctx_pc, base_url=BASE_URL),
        )
        if handle is None:
            return h.summary()

        h.assert_that(
            "Link contains the bind_ticket parameter",
            lambda: _in("?bind_ticket=bt_", handle.url),
        )
        h.assert_that(
            "Link contains no Owner Key",
            lambda: _not_in("ok_", handle.url),
        )
        h.assert_that(
            "Link contains no Device Token",
            lambda: _not_in("dt_", handle.url),
        )
        h.assert_that(
            "Link contains no owner_id",
            lambda: _not_in(owner_a, handle.url),
        )
        h.assert_that(
            "Ticket TTL is about 5 minutes",
            lambda: _eq(handle.ttl_seconds, 300),
        )

        row = h.check(
            "This ticket exists in the database",
            lambda: tickets.get_for_owner(owner_a, handle.ticket_id),
        )
        if row is not None:
            h.assert_that(
                "Only the ticket hash is stored",
                lambda: _eq(row["ticket_hash"], hash_token(handle.raw_ticket)),
            )
            h.assert_that(
                "No plaintext ticket in the database",
                lambda: _not_in(handle.raw_ticket, str(row)),
            )
            h.assert_that(
                "Initial state is pending",
                lambda: _eq(row["state"], "pending"),
            )
            h.assert_that(
                "claim hash not yet written",
                lambda: _eq(row.get("claim_hash"), None),
            )

        view = h.check("Status query returns a sanitized view", lambda: binding.status(ctx_pc, handle.ticket_id))
        if view is not None:
            h.assert_that(
                "Status view contains no hashes",
                lambda: _not_in("hash", str(view)),
            )
            h.assert_that(
                "State is pending",
                lambda: _eq(view["state"], "pending"),
            )

        # ==================================================================
        h.section("[2] Phone scans to inspect the ticket")
        preview = h.check("inspect_ticket() succeeds", lambda: binding.inspect_ticket(handle.raw_ticket))
        if preview is not None:
            h.assert_that(
                "Usable",
                lambda: _eq(preview.usable, True),
            )
            h.assert_that(
                "Owner info is sanitized (no full owner_id)",
                lambda: _eq(owner_a in preview.owner_hint, False),
            )
            h.assert_that(
                "Shows the Owner prefix",
                lambda: _in(owner_a[:8], preview.owner_hint),
            )
            h.assert_that(
                "Shows the initiating device name",
                lambda: _eq(preview.initiator_device_name, ctx_pc.device_name),
            )

        h.expect(
            "A malformed ticket is rejected",
            lambda: binding.inspect_ticket("not-a-ticket"),
            BindingError,
        )
        h.expect(
            "A non-existent ticket is rejected",
            lambda: binding.inspect_ticket("bt_" + "A" * 43),
            BindingError,
        )

        # ==================================================================
        h.section("[3] Cannot claim without approval / with a wrong claim")
        fake_claim = "bc_" + "B" * 43
        h.expect(
            "Claiming directly in pending state fails",
            lambda: binding.claim(handle.raw_ticket, fake_claim),
            BindingError,
        )

        request = h.check(
            "submit_request() phone submits the request",
            lambda: binding.submit_request(handle.raw_ticket, "My Phone", user_agent=PHONE_UA),
        )
        if request is None:
            return h.summary()

        h.assert_that(
            "State is requested after the request",
            lambda: _eq(binding.status(ctx_pc, handle.ticket_id)["state"], "requested"),
        )
        h.assert_that(
            "Desktop can see the device name and UA",
            lambda: _eq(
                (
                    binding.status(ctx_pc, handle.ticket_id)["device_name"],
                    "iPhone" in (binding.status(ctx_pc, handle.ticket_id)["user_agent"] or ""),
                ),
                ("My Phone", True),
            ),
        )

        h.expect(
            "Claim fails before approval",
            lambda: binding.claim(handle.raw_ticket, request.claim_secret),
            BindingError,
        )

        h.check("Approve this ticket", lambda: binding.approve(ctx_pc, handle.ticket_id))
        h.expect(
            "Claiming with a wrong claim secret is rejected",
            lambda: binding.claim(handle.raw_ticket, fake_claim),
            BindingError,
        )

        # ==================================================================
        h.section("[4] Phone claims an independent Device Token after approval")
        h.assert_that(
            "State becomes approved",
            lambda: _eq(binding.status(ctx_pc, handle.ticket_id)["state"], "approved"),
        )

        phone = h.check(
            "Phone claims the device with the claim secret",
            lambda: binding.claim(handle.raw_ticket, request.claim_secret),
        )
        if phone is None:
            return h.summary()

        h.assert_that(
            "Claimed Token is valid (dt_ prefix)",
            lambda: _eq(looks_like_device_token(phone.device_token), True),
        )
        h.assert_that(
            "Phone and desktop Tokens differ",
            lambda: _eq(phone.device_token == ctx_pc.device_id, False),
        )
        h.assert_that(
            "Phone device name comes from the request",
            lambda: _eq(phone.device_name, "My Phone"),
        )
        h.assert_that(
            "Ticket state becomes consumed",
            lambda: _eq(binding.status(ctx_pc, handle.ticket_id)["state"], "consumed"),
        )

        phone_ctx = h.check(
            "Phone Token resolves to the same Owner",
            lambda: device_auth.verify_device(phone.device_token),
        )
        if phone_ctx is not None:
            h.assert_that(
                "Phone and desktop have the same owner_id",
                lambda: _eq(phone_ctx.owner_id, owner_a),
            )
            h.assert_that(
                "Phone and desktop are different devices",
                lambda: _eq(phone_ctx.device_id == ctx_pc.device_id, False),
            )

        pc_ctx = device_auth.verify_device(_token_of(ctx_pc))
        h.assert_that(
            "Desktop device is unaffected",
            lambda: _eq(pc_ctx.owner_id, owner_a),
        )

        # ==================================================================
        h.section("[5] The same ticket cannot be claimed twice")
        h.expect(
            "Claiming again fails (cannot bind a second device)",
            lambda: binding.claim(handle.raw_ticket, request.claim_secret),
            BindingError,
        )
        h.expect(
            "Scanning an already-used ticket is rejected",
            lambda: binding.inspect_ticket(handle.raw_ticket),
            BindingError,
        )
        h.assert_that(
            "Device count increased by only 1 (desktop + phone)",
            lambda: _eq(device_repository.count_active_devices(owner_a), 2),
        )

        # ==================================================================
        h.section("[6] Revoke the phone")
        h.check(
            "Desktop revokes the phone device",
            lambda: device_auth.revoke_device(
                device_auth.verify_device(_token_of(ctx_pc)), phone.device_id
            ),
        )
        h.expect(
            "Revoked phone can no longer access",
            lambda: device_auth.verify_device(phone.device_token),
            DeviceRevokedError,
        )
        h.assert_that(
            "Desktop is still usable",
            lambda: _eq(
                device_auth.verify_device(_token_of(ctx_pc)).owner_id, owner_a
            ),
        )

        # ==================================================================
        h.section("[7] Revoking the initiating device invalidates its unfinished tickets")
        second = h.check(
            "Request another new ticket",
            lambda: binding.request_ticket(ctx_pc, base_url=BASE_URL),
        )
        if second is not None:
            h.check(
                "Revoke the desktop device (simulated)",
                lambda: _cancel_and_check(owner_a, ctx_pc.device_id, second.ticket_id),
            )

        # ==================================================================
        h.section("[8] Expired tickets cannot be used")
        expiring = h.check(
            "Generate a ticket and force it to expire",
            lambda: _make_expiring_ticket(ctx_pc),
        )
        if expiring is not None:
            h.expect(
                "Expired ticket cannot be inspected",
                lambda: binding.inspect_ticket(expiring.raw_ticket),
                BindingError,
            )
            h.expect(
                "Expired ticket cannot be requested",
                lambda: binding.submit_request(expiring.raw_ticket, "Late Phone"),
                BindingError,
            )
            h.assert_that(
                "State advances to expired after expiry",
                lambda: _eq(
                    tickets.get_for_owner(owner_a, expiring.ticket_id)["state"], "expired"
                ),
            )

        # ==================================================================
        h.section("[9] Cancel and reject")
        third = h.check(
            "Generate a third ticket",
            lambda: binding.request_ticket(ctx_pc, base_url=BASE_URL),
        )
        if third is not None:
            h.check("Desktop cancels the ticket", lambda: binding.cancel(ctx_pc, third.ticket_id))
            h.expect(
                "Cancelled ticket cannot be inspected",
                lambda: binding.inspect_ticket(third.raw_ticket),
                BindingError,
            )

        fourth = h.check(
            "Generate a fourth ticket",
            lambda: binding.request_ticket(ctx_pc, base_url=BASE_URL),
        )
        if fourth is not None:
            req4 = h.check(
                "Phone requests the fourth ticket",
                lambda: binding.submit_request(fourth.raw_ticket, "Rejected Phone"),
            )
            if req4 is not None:
                h.check("Desktop rejects the request", lambda: binding.reject(ctx_pc, fourth.ticket_id))
                h.expect(
                    "Phone cannot claim after rejection",
                    lambda: binding.claim(fourth.raw_ticket, req4.claim_secret),
                    BindingError,
                )

        # ==================================================================
        h.section("[10] Other Owners cannot operate on others tickets")
        fifth = h.check(
            "Generate a fifth ticket",
            lambda: binding.request_ticket(ctx_pc, base_url=BASE_URL),
        )
        if fifth is not None:
            h.assert_that(
                "Owner B cannot see Owner A ticket status",
                lambda: _eq(binding.status(ctx_b, fifth.ticket_id), None),
            )
            h.expect(
                "Owner B cannot approve Owner A ticket",
                lambda: binding.approve(ctx_b, fifth.ticket_id),
                PermissionDeniedError,
            )
            h.expect(
                "Owner B cannot cancel Owner A ticket",
                lambda: binding.cancel(ctx_b, fifth.ticket_id),
                PermissionDeniedError,
            )

        # ==================================================================
        h.section("[11] Refresh / reopening does not cause wrong binding")
        sixth = h.check(
            "Generate a sixth ticket",
            lambda: binding.request_ticket(ctx_pc, base_url=BASE_URL),
        )
        if sixth is not None:
            req6 = h.check(
                "Phone submits the request only once",
                lambda: binding.submit_request(sixth.raw_ticket, "Repeat Phone"),
            )
            if req6 is not None:
                h.expect(
                    "Submitting the request again is rejected (will not overwrite the existing request)",
                    lambda: binding.submit_request(sixth.raw_ticket, "Hijack Phone"),
                    BindingError,
                )
                h.check("Desktop approves", lambda: binding.approve(ctx_pc, sixth.ticket_id))
                first_claim = h.check(
                    "First claim succeeds",
                    lambda: binding.claim(sixth.raw_ticket, req6.claim_secret),
                )
                h.expect(
                    "Repeated claim fails (no second device is created)",
                    lambda: binding.claim(sixth.raw_ticket, req6.claim_secret),
                    BindingError,
                )
                if first_claim is not None:
                    h.assert_that(
                        "Only 1 extra device in the end",
                        lambda: _eq(device_repository.count_active_devices(owner_a), 2),
                    )

    finally:
        h.section("[Cleanup]")
        h.check("Clean up test data", lambda: _cleanup(owner_ids))

    return h.summary()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _require_binding_schema() -> bool:
    try:
        get_supabase_client().table("device_bind_tickets").select("id").limit(1).execute()
        return True
    except Exception as exc:  # noqa: BLE001
        print("\n" + "!" * 68)
        print("[Missing database migration] device_bind_tickets is unavailable:")
        print(f"  {exc}")
        print("Please run the following in Supabase -> SQL Editor:")
        print("  database/migrations/0005_device_qr_binding.sql")
        print("!" * 68)
        return False


_TOKENS: dict[str, str] = {}


def _make_ctx() -> tuple[OwnerContext, str]:
    """Create Owner + one bound device and remember that device plaintext Token (test only)."""
    owner, key = owner_manager.create_owner()
    bind = device_auth.bind_device(key, "Bind Test Device")
    _TOKENS[bind.device_id] = bind.device_token
    return device_auth.verify_device(bind.device_token), owner["owner_id"]


def _token_of(ctx: OwnerContext) -> str:
    token = _TOKENS.get(ctx.device_id or "")
    assert token, "test internal error: could not get the device Token"
    return token


def _make_expiring_ticket(ctx: OwnerContext) -> binding.TicketHandle:
    handle = binding.request_ticket(ctx, base_url=BASE_URL)
    get_supabase_client().table("device_bind_tickets").update(
        {"expires_at": "2000-01-01T00:00:00+00:00"}
    ).eq("id", handle.ticket_id).execute()
    return handle


def _cancel_and_check(owner_id: str, device_id: str, ticket_id: str) -> None:
    """Call the invalidation logic directly (without really revoking the test device, to avoid affecting later cases)."""
    from services.device_binding_service import on_device_revoked

    on_device_revoked(owner_id, device_id)
    row = tickets.get_for_owner(owner_id, ticket_id)
    assert row is not None and row["state"] == "cancelled", f"ticket was not invalidated: {row}"


def _assert_none(value: Any) -> None:
    assert value is None, f"Expected None, got {value!r}"


def _cleanup(owner_ids: list[str]) -> None:
    client = get_supabase_client()
    for owner_id in owner_ids:
        try:
            client.table("device_bind_tickets").delete().eq("owner_id", owner_id).execute()
        except Exception as exc:  # noqa: BLE001
            print(f"       [WARN] failed to clean up tickets: {exc}")
        cleanup_owner(owner_id)
        assert owner_manager.get_owner(owner_id) is None, f"owner {owner_id} was not cleaned up"


def _eq(actual, expected) -> None:
    assert actual == expected, f"Expected {expected!r}, got {actual!r}"


def _in(needle: str, haystack: str) -> None:
    assert needle in haystack, f"{needle!r} is not present"


def _not_in(needle: str, haystack: str) -> None:
    assert needle not in haystack, f"{needle!r} should not appear"


if __name__ == "__main__":
    sys.exit(main())
