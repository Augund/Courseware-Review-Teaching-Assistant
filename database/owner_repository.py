"""Data access for the owners table.

Phase 1 only needs "ensure the owner row exists" and "query by owner_id", to provide a foreign-key
target for other tables. Phase 2's Owner Key binding extends this module incrementally,
without changing existing function signatures.
"""

from __future__ import annotations

from typing import Any

from database.supabase_client import (
    ConflictError,
    fetch_one,
    insert_row,
    require_text,
)

OWNER_ID_MIN_LEN = 6
OWNER_ID_MAX_LEN = 128


def _normalize_owner_id(owner_id: str) -> str:
    return require_text(
        owner_id,
        "owner_id",
        min_len=OWNER_ID_MIN_LEN,
        max_len=OWNER_ID_MAX_LEN,
    )


def get_owner(owner_id: str) -> dict[str, Any] | None:
    """Query an owner by business key owner_id; returns None if it does not exist."""
    return fetch_one("owners", {"owner_id": _normalize_owner_id(owner_id)}, "query owner")


def ensure_owner(owner_id: str) -> dict[str, Any]:
    """Idempotently ensure the owner exists and return the row.

    Under concurrency, two requests may insert at the same time: catch the unique constraint conflict and query again.
    """
    normalized = _normalize_owner_id(owner_id)
    existing = get_owner(normalized)
    if existing is not None:
        return existing

    try:
        return insert_row("owners", {"owner_id": normalized}, "create owner")
    except ConflictError:
        row = get_owner(normalized)
        if row is None:  # pragma: no cover - extreme race
            raise
        return row


__all__ = ["get_owner", "ensure_owner"]
