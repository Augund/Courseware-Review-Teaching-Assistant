"""Data access for the device_bind_tickets table: one-time tickets for QR-code device binding.

Security conventions:
  * The database stores only the sha256 of the ticket and claim secret; plaintext appears only in the QR code / phone session;
  * Every "state change" is a **conditional update with a precondition state**,
    using the returned row count to confirm it really succeeded, avoiding double writes under concurrency;
  * Claiming a new device goes through the `claim_device_bind_ticket()` RPC (row lock + conditional update),
    guaranteeing one ticket can produce only one device.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from auth.tokens import is_hash
from database.supabase_client import (
    RepositoryError,
    ValidationError,
    fetch_one,
    fetch_rows,
    get_supabase_client,
    insert_row,
    require_text,
    require_uuid,
)
from database.storage_repository import is_missing_quota_schema

logger = logging.getLogger(__name__)

TICKET_TABLE = "device_bind_tickets"

#: Ticket state machine
STATE_PENDING = "pending"        # QR code generated, waiting for the phone to scan
STATE_REQUESTED = "requested"    # Phone requested, waiting for desktop approval
STATE_APPROVED = "approved"      # Desktop approved, waiting for the phone to claim the Token
STATE_CONSUMED = "consumed"      # Successfully bound
STATE_CANCELLED = "cancelled"    # Actively cancelled
STATE_EXPIRED = "expired"        # Timed out

#: States that can still progress
ACTIVE_STATES = (STATE_PENDING, STATE_REQUESTED, STATE_APPROVED)
#: Terminal states
FINAL_STATES = (STATE_CONSUMED, STATE_CANCELLED, STATE_EXPIRED)

DEVICE_NAME_MAX = 100
MAX_ACTIVE_TICKETS = 3


class BindingSchemaMissingError(RepositoryError):
    """0005_device_qr_binding.sql has not been run yet."""


def _translate(exc: Exception, context: str) -> RepositoryError:
    if is_missing_quota_schema(exc) or "device_bind_tickets" in str(exc).lower():
        return BindingSchemaMissingError(
            f"{context} failed: the QR binding table/functions are unavailable. "
            "Please run database/migrations/0005_device_qr_binding.sql in the Supabase SQL Editor first. "
            f"({exc})"
        )
    return RepositoryError(f"{context} failed: {exc}")


def _validate_hash(value: str, field: str) -> str:
    text = require_text(value, field, max_len=64)
    if not is_hash(text):
        raise ValidationError(f"{field} must be a 64-character sha256 hex digest")
    return text


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _default_active_limit() -> int:
    try:
        from config.settings import get_settings

        return int(get_settings().bind_ticket_active_limit)
    except Exception:  # noqa: BLE001
        return MAX_ACTIVE_TICKETS


# ---------------------------------------------------------------------------
# Create
# ---------------------------------------------------------------------------
def create_ticket(
    owner_id: str,
    initiator_device_id: str,
    ticket_hash: str,
    *,
    ttl_seconds: int,
) -> dict[str, Any]:
    """Insert a new ticket.

    Before each creation, tickets under this Owner that are **expired but still active** are marked expired,
    ensuring the "active ticket count" reflects genuinely usable tickets.
    """
    owner_id = require_text(owner_id, "owner_id", max_len=128)
    initiator_device_id = require_uuid(initiator_device_id, "initiator_device_id")
    ticket_hash = _validate_hash(ticket_hash, "ticket_hash")
    ttl = max(60, min(int(ttl_seconds), 1800))

    expire_stale(owner_id)

    payload = {
        "owner_id": owner_id,
        "initiator_device_id": initiator_device_id,
        "ticket_hash": ticket_hash,
        "state": STATE_PENDING,
        "expires_at": (_now() + timedelta(seconds=ttl)).isoformat(),
    }
    try:
        return insert_row(TICKET_TABLE, payload, "create QR binding ticket")
    except Exception as exc:  # noqa: BLE001
        raise _translate(exc, "create QR binding ticket") from exc


# ---------------------------------------------------------------------------
# Read
# ---------------------------------------------------------------------------
def _client():
    return get_supabase_client()


def _execute(builder, context: str):
    try:
        return builder.execute().data or []
    except Exception as exc:  # noqa: BLE001
        raise _translate(exc, context) from exc


def get_by_hash(ticket_hash: str) -> dict[str, Any] | None:
    """Look up by ticket hash (used when the phone scans)."""
    ticket_hash = _validate_hash(ticket_hash, "ticket_hash")
    try:
        return fetch_one(TICKET_TABLE, {"ticket_hash": ticket_hash}, "query QR binding ticket")
    except Exception as exc:  # noqa: BLE001
        raise _translate(exc, "query QR binding ticket") from exc


def get_for_owner(owner_id: str, ticket_id: str) -> dict[str, Any] | None:
    """Look up by id, always filtered by owner (used by desktop status polling)."""
    owner_id = require_text(owner_id, "owner_id", max_len=128)
    ticket_id = require_uuid(ticket_id, "ticket_id")
    try:
        return fetch_one(TICKET_TABLE, {"id": ticket_id, "owner_id": owner_id}, "query QR binding ticket")
    except Exception as exc:  # noqa: BLE001
        raise _translate(exc, "query QR binding ticket") from exc


def list_for_owner(owner_id: str, *, limit: int = 10) -> list[dict[str, Any]]:
    owner_id = require_text(owner_id, "owner_id", max_len=128)
    try:
        return fetch_rows(
            TICKET_TABLE,
            {"owner_id": owner_id},
            "list QR binding tickets",
            order_by="created_at",
            descending=True,
            limit=max(1, min(int(limit), 50)),
        )
    except Exception as exc:  # noqa: BLE001
        raise _translate(exc, "list QR binding tickets") from exc


def count_active(owner_id: str) -> int:
    """Number of tickets for this Owner that can still progress."""
    owner_id = require_text(owner_id, "owner_id", max_len=128)
    expire_stale(owner_id)
    rows = fetch_rows(
        TICKET_TABLE,
        {"owner_id": owner_id},
        "count active QR binding tickets",
        limit=50,
    )
    now = _now()
    return sum(
        1
        for row in rows
        if row.get("state") in ACTIVE_STATES and _is_future(row.get("expires_at"), now)
    )


# ---------------------------------------------------------------------------
# State transitions (all conditional updates; returns whether it actually changed)
# ---------------------------------------------------------------------------
def _conditional_update(
    match: dict[str, Any],
    payload: dict[str, Any],
    context: str,
) -> list[dict[str, Any]]:
    builder = _client().table(TICKET_TABLE).update(payload)
    for key, value in match.items():
        builder = builder.eq(key, value)
    return _execute(builder, context)


def mark_requested(
    ticket_hash: str,
    *,
    claim_hash: str,
    device_name: str,
    user_agent: str | None,
) -> dict[str, Any] | None:
    """Phone requests binding: pending → requested (also writes the claim hash and device name)."""
    ticket_hash = _validate_hash(ticket_hash, "ticket_hash")
    claim_hash = _validate_hash(claim_hash, "claim_hash")
    device_name = require_text(device_name, "device_name", max_len=DEVICE_NAME_MAX)
    name = device_name.strip()
    if not name:
        raise ValidationError("The device name must not be empty")

    rows = _conditional_update(
        {"ticket_hash": ticket_hash, "state": STATE_PENDING},
        {
            "state": STATE_REQUESTED,
            "claim_hash": claim_hash,
            "requested_device_name": name,
            "requested_user_agent": (user_agent or "")[:500] or None,
            "requested_at": _now().isoformat(),
        },
        "submit binding request",
    )
    return rows[0] if rows else None


def mark_approved(owner_id: str, ticket_id: str) -> dict[str, Any] | None:
    """Desktop approval: requested → approved."""
    owner_id = require_text(owner_id, "owner_id", max_len=128)
    ticket_id = require_uuid(ticket_id, "ticket_id")
    rows = _conditional_update(
        {"id": ticket_id, "owner_id": owner_id, "state": STATE_REQUESTED},
        {"state": STATE_APPROVED, "approved_at": _now().isoformat()},
        "approve binding request",
    )
    return rows[0] if rows else None


def mark_rejected(owner_id: str, ticket_id: str) -> dict[str, Any] | None:
    """Desktop rejection: requested/approved → cancelled (can also be reverted after approval)."""
    owner_id = require_text(owner_id, "owner_id", max_len=128)
    ticket_id = require_uuid(ticket_id, "ticket_id")
    for state in (STATE_REQUESTED, STATE_APPROVED):
        rows = _conditional_update(
            {"id": ticket_id, "owner_id": owner_id, "state": state},
            {"state": STATE_CANCELLED, "closed_at": _now().isoformat()},
            "reject binding request",
        )
        if rows:
            return rows[0]
    return None


def mark_cancelled(owner_id: str, ticket_id: str) -> dict[str, Any] | None:
    """Cancel (from desktop or phone). Any active state is invalidated."""
    owner_id = require_text(owner_id, "owner_id", max_len=128)
    ticket_id = require_uuid(ticket_id, "ticket_id")
    for state in ACTIVE_STATES:
        rows = _conditional_update(
            {"id": ticket_id, "owner_id": owner_id, "state": state},
            {"state": STATE_CANCELLED, "closed_at": _now().isoformat()},
            "cancel QR binding",
        )
        if rows:
            return rows[0]
    return get_for_owner(owner_id, ticket_id)


def cancel_by_hash(ticket_hash: str) -> bool:
    """Phone cancels the ticket it just scanned (only pending/requested can be cancelled)."""
    ticket_hash = _validate_hash(ticket_hash, "ticket_hash")
    for state in (STATE_PENDING, STATE_REQUESTED):
        rows = _conditional_update(
            {"ticket_hash": ticket_hash, "state": state},
            {"state": STATE_CANCELLED, "closed_at": _now().isoformat()},
            "cancel QR binding",
        )
        if rows:
            return True
    return False


def cancel_active_for_device(owner_id: str, device_id: str) -> int:
    """When a device is revoked, also invalidate the unfinished tickets it initiated."""
    owner_id = require_text(owner_id, "owner_id", max_len=128)
    device_id = require_uuid(device_id, "device_id")
    count = 0
    for state in ACTIVE_STATES:
        rows = _conditional_update(
            {"owner_id": owner_id, "initiator_device_id": device_id, "state": state},
            {"state": STATE_CANCELLED, "closed_at": _now().isoformat()},
            "invalidate binding tickets initiated by the device",
        )
        count += len(rows)
    return count


def expire_stale(owner_id: str) -> int:
    """Mark tickets under this Owner that are expired but still active as expired."""
    owner_id = require_text(owner_id, "owner_id", max_len=128)
    now_iso = _now().isoformat()
    count = 0
    for state in ACTIVE_STATES:
        rows = _execute(
            _client()
            .table(TICKET_TABLE)
            .update({"state": STATE_EXPIRED, "closed_at": now_iso})
            .eq("owner_id", owner_id)
            .eq("state", state)
            .lt("expires_at", now_iso),
            "reclaim expired QR binding tickets",
        )
        count += len(rows) if isinstance(rows, list) else 0
    return count


# ---------------------------------------------------------------------------
# Claim a new device (RPC)
# ---------------------------------------------------------------------------
def claim_device(
    ticket_hash: str,
    claim_hash: str,
    device_token_hash: str,
) -> dict[str, Any] | None:
    """Exchange an approved ticket for a new device; returns None on failure.

    Atomicity is guaranteed by `claim_device_bind_ticket()` (row lock + conditional update):
    one ticket produces at most 1 device, and repeated calls only get an empty result.
    """
    ticket_hash = _validate_hash(ticket_hash, "ticket_hash")
    claim_hash = _validate_hash(claim_hash, "claim_hash")
    device_token_hash = _validate_hash(device_token_hash, "device_token_hash")

    client = _client()
    try:
        response = client.rpc(
            "claim_device_bind_ticket",
            {
                "p_ticket_hash": ticket_hash,
                "p_claim_hash": claim_hash,
                "p_device_token_hash": device_token_hash,
            },
        ).execute()
    except Exception as exc:  # noqa: BLE001
        raise _translate(exc, "claim new device") from exc

    data = getattr(response, "data", None)
    row: dict[str, Any] = {}
    if isinstance(data, list):
        row = data[0] if data else {}
    elif isinstance(data, dict):
        row = data

    if not row or not row.get("device_id"):
        return None
    return {
        "owner_id": row.get("owner_id"),
        "device_id": str(row["device_id"]),
        "device_name": row.get("device_name"),
    }


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _is_future(value: Any, now: datetime) -> bool:
    if value is None:
        return False
    try:
        if isinstance(value, datetime):
            parsed = value
        else:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return False
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed > now


def public_ticket_view(ticket: dict[str, Any] | None) -> dict[str, Any] | None:
    """Sanitized ticket info: **contains no hashes**."""
    if ticket is None:
        return None
    return {
        "id": ticket.get("id"),
        "state": ticket.get("state"),
        "device_name": ticket.get("requested_device_name"),
        "user_agent": ticket.get("requested_user_agent"),
        "created_at": ticket.get("created_at"),
        "expires_at": ticket.get("expires_at"),
        "requested_at": ticket.get("requested_at"),
        "approved_at": ticket.get("approved_at"),
        "result_device_id": ticket.get("result_device_id"),
    }


__all__ = [
    "ACTIVE_STATES",
    "BindingSchemaMissingError",
    "FINAL_STATES",
    "MAX_ACTIVE_TICKETS",
    "STATE_APPROVED",
    "STATE_CANCELLED",
    "STATE_CONSUMED",
    "STATE_EXPIRED",
    "STATE_PENDING",
    "STATE_REQUESTED",
    "TICKET_TABLE",
    "cancel_active_for_device",
    "cancel_by_hash",
    "claim_device",
    "count_active",
    "create_ticket",
    "expire_stale",
    "get_by_hash",
    "get_for_owner",
    "list_for_owner",
    "mark_approved",
    "mark_cancelled",
    "mark_rejected",
    "mark_requested",
    "public_ticket_view",
]
