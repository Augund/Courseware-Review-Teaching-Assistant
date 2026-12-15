"""Data access for the devices table: device binding records.

Security conventions:
  * Only the sha256 hash of device_token is stored, never the plaintext.
  * Queries always include owner_id (the server's service_role bypasses RLS).
  * Revoking a device is a soft delete (revoked_at), keeping an audit trail.
"""

from __future__ import annotations

from typing import Any

from auth.tokens import is_hash
from database.supabase_client import (
    NotFoundError,
    ValidationError,
    delete_rows,
    fetch_one,
    fetch_rows,
    insert_row,
    require_text,
    require_uuid,
    update_rows,
    utc_now_iso,
)

DEVICE_TABLE = "devices"

DEVICE_NAME_MIN = 1
DEVICE_NAME_MAX = 100


def _validate_device_name(device_name: str) -> str:
    return require_text(
        device_name,
        "device_name",
        min_len=DEVICE_NAME_MIN,
        max_len=DEVICE_NAME_MAX,
    )


def _validate_token_hash(token_hash: str) -> str:
    text = require_text(token_hash, "device_token_hash", max_len=64)
    if not is_hash(text):
        raise ValidationError("device_token_hash must be a 64-character lowercase sha256 hex digest")
    return text


def create_device(
    owner_id: str,
    device_name: str,
    token_hash: str,
    *,
    user_agent: str | None = None,
) -> dict[str, Any]:
    """Insert a device record (the owner must already exist)."""
    owner_id = require_text(owner_id, "owner_id", max_len=128)
    payload: dict[str, Any] = {
        "owner_id": owner_id,
        "device_name": _validate_device_name(device_name),
        "device_token_hash": _validate_token_hash(token_hash),
    }
    if user_agent:
        payload["user_agent"] = str(user_agent)[:500]
    return insert_row(DEVICE_TABLE, payload, "create device record")


def get_device_by_token_hash(token_hash: str) -> dict[str, Any] | None:
    """Look up a device by Token hash (the only entry point for resolving login state)."""
    return fetch_one(
        DEVICE_TABLE,
        {"device_token_hash": _validate_token_hash(token_hash)},
        "query device by Token hash",
    )


def get_device(device_id: str, owner_id: str | None = None) -> dict[str, Any] | None:
    """Query a device by id; when owner_id is given, also verify ownership."""
    match: dict[str, Any] = {"id": require_uuid(device_id, "device_id")}
    if owner_id is not None:
        match["owner_id"] = require_text(owner_id, "owner_id", max_len=128)
    return fetch_one(DEVICE_TABLE, match, "query device")


def list_devices(
    owner_id: str,
    *,
    include_revoked: bool = True,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """List an owner's devices, newest bound first.

    Note: the return value includes device_token_hash; the display layer must strip it.
    """
    owner_id = require_text(owner_id, "owner_id", max_len=128)
    rows = fetch_rows(
        DEVICE_TABLE,
        {"owner_id": owner_id},
        "list devices",
        order_by="created_at",
        descending=True,
        limit=max(1, min(int(limit), 200)),
    )
    if include_revoked:
        return rows
    return [row for row in rows if not row.get("revoked_at")]


def public_device_view(row: dict[str, Any]) -> dict[str, Any]:
    """Sanitized device info for UI display."""
    return {
        "id": row.get("id"),
        "device_name": row.get("device_name"),
        "created_at": row.get("created_at"),
        "last_seen_at": row.get("last_seen_at"),
        "revoked_at": row.get("revoked_at"),
        "user_agent": row.get("user_agent"),
        "is_active": not row.get("revoked_at"),
    }


def update_last_seen(device_id: str) -> dict[str, Any] | None:
    """Update the last-seen time."""
    device_id = require_uuid(device_id, "device_id")
    rows = update_rows(
        DEVICE_TABLE,
        {"last_seen_at": utc_now_iso()},
        {"id": device_id},
        "update device activity time",
    )
    return rows[0] if rows else None


def revoke_device(device_id: str, owner_id: str) -> dict[str, Any]:
    """Revoke a device (idempotent: returns the row as-is if already revoked)."""
    device_id = require_uuid(device_id, "device_id")
    owner_id = require_text(owner_id, "owner_id", max_len=128)

    device = get_device(device_id, owner_id)
    if device is None:
        raise NotFoundError(f"The device does not exist or does not belong to this owner: {device_id}")
    if device.get("revoked_at"):
        return device

    rows = update_rows(
        DEVICE_TABLE,
        {"revoked_at": utc_now_iso()},
        {"id": device_id, "owner_id": owner_id},
        "revoke device",
    )
    if not rows:
        raise NotFoundError(f"Revocation failed; the device does not exist: {device_id}")
    return rows[0]


def revoke_all_devices(owner_id: str, *, except_device_id: str | None = None) -> int:
    """Revoke all of this owner's devices (optionally keeping the current device)."""
    owner_id = require_text(owner_id, "owner_id", max_len=128)
    count = 0
    for row in list_devices(owner_id):
        if row.get("revoked_at"):
            continue
        if except_device_id and row["id"] == except_device_id:
            continue
        revoke_device(row["id"], owner_id)
        count += 1
    return count


def delete_device(device_id: str, owner_id: str) -> bool:
    """Physically delete a device (for test cleanup only)."""
    device_id = require_uuid(device_id, "device_id")
    owner_id = require_text(owner_id, "owner_id", max_len=128)
    return delete_rows(
        DEVICE_TABLE,
        {"id": device_id, "owner_id": owner_id},
        "delete device",
    ) > 0


def count_active_devices(owner_id: str) -> int:
    return len(list_devices(owner_id, include_revoked=False))


__all__ = [
    "DEVICE_TABLE",
    "count_active_devices",
    "create_device",
    "delete_device",
    "get_device",
    "get_device_by_token_hash",
    "list_devices",
    "public_device_view",
    "revoke_all_devices",
    "revoke_device",
    "update_last_seen",
]
