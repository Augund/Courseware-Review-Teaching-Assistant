"""Data access for the storage_reservations table + storage quota RPCs.

Responsibility boundaries:
  * This module is the only place that calls the `storage_reservations` table and the quota RPCs;
  * Business decisions (whether it can upload, what to tell the user) live in services/storage_quota_service.py;
  * Real used space comes from `public.storage_usage_total()`, which is counted over storage.objects by a
    SECURITY DEFINER function defined in database/migrations/0004_storage_quota.sql — **not** estimated from local records.

Concurrency guarantee:
  * `reserve_storage_slot()` performs "reclaim expired reservations → read real used → add uncommitted reservations →
    decide → write reservation" under a PostgreSQL transaction-level advisory lock,
    so two devices uploading at the same time cannot both claim the same remaining capacity.
"""

from __future__ import annotations

import logging
from typing import Any

from database.supabase_client import (
    RepositoryError,
    ValidationError,
    delete_rows,
    fetch_rows,
    get_supabase_client,
    require_text,
    require_uuid,
)

logger = logging.getLogger(__name__)

RESERVATION_TABLE = "storage_reservations"

RESERVATION_STATUSES = {"reserved", "committed", "released"}

#: Error characteristics returned by PostgREST when the migration has not been run
_MISSING_SCHEMA_MARKERS = (
    "does not exist",
    "could not find the function",
    "schema cache",
    "pgrst202",
    "pgrst205",
)


def is_missing_quota_schema(exc: Exception) -> bool:
    """Whether the exception comes from "the 0004 migration has not been run yet"."""
    message = str(exc).lower()
    return any(marker in message for marker in _MISSING_SCHEMA_MARKERS)


class QuotaSchemaMissingError(RepositoryError):
    """0004_storage_quota.sql has not been run yet."""


# ---------------------------------------------------------------------------
# Real usage
# ---------------------------------------------------------------------------
def _call_rpc(function: str, params: dict[str, Any], context: str) -> Any:
    client = get_supabase_client()
    try:
        response = client.rpc(function, params).execute()
    except Exception as exc:  # noqa: BLE001
        if is_missing_quota_schema(exc):
            raise QuotaSchemaMissingError(
                f"{context} failed: {function}() does not exist. "
                "Please run database/migrations/0004_storage_quota.sql in the Supabase SQL Editor first"
            ) from exc
        raise RepositoryError(f"{context} failed: {exc}") from exc
    return getattr(response, "data", None)


def _normalize_usage(data: Any) -> dict[str, int]:
    """The RPC returns 0/1 rows; normalize to {object_count, total_bytes}."""
    row: dict[str, Any] = {}
    if isinstance(data, list):
        row = data[0] if data else {}
    elif isinstance(data, dict):
        row = data
    elif data is not None:
        row = getattr(data, "data", None) or {}

    def _int(key: str) -> int:
        try:
            return max(0, int(row.get(key) or 0))
        except (TypeError, ValueError):
            return 0

    return {"object_count": _int("object_count"), "total_bytes": _int("total_bytes")}


def get_bucket_usage(bucket: str) -> dict[str, int]:
    """Real usage of the whole bucket (object count + bytes)."""
    bucket = require_text(bucket, "bucket", max_len=128)
    data = _call_rpc(
        "storage_usage_total",
        {"p_bucket": bucket},
        f"count usage of bucket {bucket}",
    )
    return _normalize_usage(data)


def get_prefix_usage(bucket: str, prefix: str) -> dict[str, int]:
    """Real usage under a prefix (e.g. `{owner_id}/`)."""
    bucket = require_text(bucket, "bucket", max_len=128)
    data = _call_rpc(
        "storage_usage_by_prefix",
        {"p_bucket": bucket, "p_prefix": prefix or ""},
        f"count usage of bucket {bucket} prefix {prefix}",
    )
    return _normalize_usage(data)


# ---------------------------------------------------------------------------
# Capacity reservations
# ---------------------------------------------------------------------------
def reserve_slot(
    owner_id: str,
    bucket: str,
    storage_path: str,
    file_size: int,
    total_bytes: int,
    *,
    ttl_seconds: int = 900,
) -> dict[str, Any] | None:
    """Atomically reserve a slice of capacity.

    Returns the reservation row `{id, expires_at, ...}`; returns **None** when capacity is insufficient (not an exception).
    """
    owner_id = require_text(owner_id, "owner_id", max_len=128)
    bucket = require_text(bucket, "bucket", max_len=128)
    storage_path = require_text(storage_path, "storage_path", max_len=1024)
    if int(file_size) <= 0:
        raise ValidationError("file_size must be greater than 0")
    if int(total_bytes) <= 0:
        raise ValidationError("total_bytes must be greater than 0")

    data = _call_rpc(
        "reserve_storage_slot",
        {
            "p_owner_id": owner_id,
            "p_bucket": bucket,
            "p_storage_path": storage_path,
            "p_file_size": int(file_size),
            "p_total_bytes": int(total_bytes),
            "p_ttl_seconds": max(60, min(int(ttl_seconds), 3600)),
        },
        "reserve storage capacity",
    )
    row = _first_row(data)
    if not row or not row.get("reservation_id"):
        logger.info(
            "Capacity reservation rejected: owner=%s size=%d total=%d", owner_id, int(file_size), int(total_bytes)
        )
        return None

    reservation_id = str(row["reservation_id"])
    fetched = get_reservation(reservation_id, owner_id)
    return fetched or {"id": reservation_id, "expires_at": row.get("expires_at")}


def _first_row(data: Any) -> dict[str, Any]:
    if isinstance(data, list):
        return data[0] if data else {}
    if isinstance(data, dict):
        return data
    return {}


def commit_reservation(reservation_id: str, file_id: str | None = None) -> bool:
    """Mark the reservation as successfully committed (idempotent: returns False if no longer reserved)."""
    reservation_id = require_uuid(reservation_id, "reservation_id")
    params: dict[str, Any] = {"p_reservation_id": reservation_id}
    if file_id:
        params["p_file_id"] = require_uuid(file_id, "file_id")
    data = _call_rpc("commit_storage_reservation", params, "commit capacity reservation")
    return bool(data)


def release_reservation(reservation_id: str) -> bool:
    """Release the reservation (idempotent)."""
    reservation_id = require_uuid(reservation_id, "reservation_id")
    data = _call_rpc(
        "release_storage_reservation",
        {"p_reservation_id": reservation_id},
        "release capacity reservation",
    )
    return bool(data)


def get_reservation(reservation_id: str, owner_id: str) -> dict[str, Any] | None:
    reservation_id = require_uuid(reservation_id, "reservation_id")
    owner_id = require_text(owner_id, "owner_id", max_len=128)
    rows = fetch_rows(
        RESERVATION_TABLE,
        {"id": reservation_id, "owner_id": owner_id},
        "query capacity reservation",
        limit=1,
    )
    return rows[0] if rows else None


def list_reservations(
    owner_id: str,
    *,
    status: str | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    owner_id = require_text(owner_id, "owner_id", max_len=128)
    match: dict[str, Any] = {"owner_id": owner_id}
    if status is not None:
        if status not in RESERVATION_STATUSES:
            raise ValidationError(f"Invalid status: {status!r}")
        match["status"] = status
    return fetch_rows(
        RESERVATION_TABLE,
        match,
        "list capacity reservations",
        order_by="created_at",
        descending=True,
        limit=max(1, min(int(limit), 200)),
    )


def sum_active_reservations() -> int:
    """Bytes held by valid uncommitted reservations globally (across Owners).

    The 1 GB is a global quota, so this cannot filter by owner; the SQL function `storage_reserved_total()`
    aggregates inside the database, avoiding pulling the whole table into the application layer.
    """
    data = _call_rpc("storage_reserved_total", {}, "sum uncommitted reservations")
    if isinstance(data, list):
        data = data[0] if data else 0
    if isinstance(data, dict):
        data = data.get("storage_reserved_total") or data.get("sum") or 0
    try:
        return max(0, int(data or 0))
    except (TypeError, ValueError):
        return 0


def delete_reservation(owner_id: str, reservation_id: str) -> bool:
    """Physically delete (for test cleanup only).

    The normal flow is always a "state transition" rather than deletion, keeping records for troubleshooting.
    Expired reservations are reclaimed automatically by `reserve_storage_slot()` on each call.
    """
    owner_id = require_text(owner_id, "owner_id", max_len=128)
    reservation_id = require_uuid(reservation_id, "reservation_id")
    return (
        delete_rows(
            RESERVATION_TABLE,
            {"id": reservation_id, "owner_id": owner_id},
            "delete capacity reservation",
        )
        > 0
    )


__all__ = [
    "RESERVATION_STATUSES",
    "RESERVATION_TABLE",
    "QuotaSchemaMissingError",
    "commit_reservation",
    "delete_reservation",
    "get_bucket_usage",
    "get_prefix_usage",
    "get_reservation",
    "is_missing_quota_schema",
    "list_reservations",
    "release_reservation",
    "reserve_slot",
    "sum_active_reservations",
]
