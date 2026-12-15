"""Owner initialization and Owner Key management.

Flow:
  * First startup (owners table empty): generate a UUID owner_id + a random Owner Key,
    the plaintext Key is returned once and only its hash is stored in the database.
  * Binding a new device: the user enters the Owner Key → the server locates the owner by hash.
  * Rotating the Key: must be initiated by an authenticated device (see auth.device_auth.regenerate_owner_key).
"""

from __future__ import annotations

import logging
import uuid
from typing import Any

from auth.tokens import (
    constant_time_equals,
    generate_owner_key,
    hash_token,
    looks_like_owner_key,
    mask_secret,
)
from config.settings import get_settings
from database.supabase_client import (
    ConflictError,
    NotFoundError,
    ValidationError,
    fetch_one,
    fetch_rows,
    insert_row,
    require_text,
    update_rows,
    utc_now_iso,
)

logger = logging.getLogger(__name__)

OWNER_TABLE = "owners"


# ---------------------------------------------------------------------------
# Queries
# ---------------------------------------------------------------------------
def count_owners() -> int:
    """Number of Owners in the system (expected to be 1 for this project)."""
    rows = fetch_rows(OWNER_TABLE, {}, "count owners", columns="id", limit=200)
    return len(rows)


def get_owner(owner_id: str) -> dict[str, Any] | None:
    owner_id = require_text(owner_id, "owner_id", max_len=128)
    return fetch_one(OWNER_TABLE, {"owner_id": owner_id}, "query owner")


def get_single_owner() -> dict[str, Any] | None:
    """Get the single Owner in the system (personal app scenario)."""
    rows = fetch_rows(
        OWNER_TABLE,
        {},
        "query owner",
        order_by="created_at",
        descending=False,
        limit=2,
    )
    if not rows:
        return None
    if len(rows) > 1:
        logger.warning("owners table has %d rows; get_single_owner() returns the earliest", len(rows))
    return rows[0]


def get_owner_by_key(owner_key: str) -> dict[str, Any] | None:
    """Locate an Owner by Owner Key. Returns None if the Key is wrong."""
    if not looks_like_owner_key(owner_key):
        return None
    return fetch_one(
        OWNER_TABLE,
        {"owner_key_hash": hash_token(owner_key)},
        "query owner by Owner Key",
    )


def verify_owner_key(owner_key: str) -> dict[str, Any] | None:
    """Verify the Owner Key; returns the owner row on success."""
    return get_owner_by_key(owner_key)


def has_owner_key(owner: dict[str, Any] | None) -> bool:
    return bool(owner and owner.get("owner_key_hash"))


# ---------------------------------------------------------------------------
# Creation and rotation
# ---------------------------------------------------------------------------
def create_owner(owner_key: str | None = None) -> tuple[dict[str, Any], str]:
    """Create an Owner and return (owner row, plaintext Owner Key).

    The plaintext Key is never stored; callers must display it only once.
    """
    key = owner_key or generate_owner_key()
    if not looks_like_owner_key(key):
        raise ValidationError("Invalid Owner Key format; it must start with ok_ and be long enough")

    payload = {
        "owner_id": str(uuid.uuid4()),
        "owner_key_hash": hash_token(key),
        "owner_key_created_at": utc_now_iso(),
        "last_seen_at": utc_now_iso(),
    }
    owner = insert_row(OWNER_TABLE, payload, "create owner (with Owner Key)")
    logger.info("Created owner %s, Owner Key=%s", owner["owner_id"], mask_secret(key))
    return owner, key


def set_owner_key(owner_id: str, owner_key: str | None = None) -> tuple[dict[str, Any], str]:
    """Set/reset the Owner Key for an existing owner (for initialization and tests)."""
    owner_id = require_text(owner_id, "owner_id", max_len=128)
    key = owner_key or generate_owner_key()
    if not looks_like_owner_key(key):
        raise ValidationError("Invalid Owner Key format")

    rows = update_rows(
        OWNER_TABLE,
        {"owner_key_hash": hash_token(key), "owner_key_created_at": utc_now_iso()},
        {"owner_id": owner_id},
        "set Owner Key",
    )
    if not rows:
        raise NotFoundError(f"owner does not exist: {owner_id}")
    return rows[0], key


def rotate_owner_key(owner_id: str) -> str:
    """Generate a brand-new Owner Key that takes effect immediately, returning the plaintext (shown once).

    The old Key becomes invalid immediately; already-bound devices are unaffected (they authenticate with their device Token).
    """
    owner_id = require_text(owner_id, "owner_id", max_len=128)
    _, key = set_owner_key(owner_id)
    logger.info("Owner Key for owner %s rotated: %s", owner_id, mask_secret(key))
    return key


def bootstrap_owner(bootstrap_key: str | None = None) -> dict[str, Any] | None:
    """First-startup initialization.

    * An Owner already exists → return None (do not create duplicates).
    * If AUTH_BOOTSTRAP_KEY is configured, the correct passphrase is required, preventing "the first visitor becomes the Owner".
    """
    expected = get_settings().auth_bootstrap_key
    if expected:
        provided = (bootstrap_key or "").strip()
        if not provided or not constant_time_equals(provided, expected):
            raise ValidationError("Incorrect initialization passphrase; refusing to create an Owner")

    if count_owners() > 0:
        return None

    try:
        owner, key = create_owner()
    except ConflictError:
        # Concurrent initialization: another request already created it; treat as done
        logger.info("Owner was created by a concurrent request; skipping initialization")
        return None
    return {"owner": owner, "owner_key": key}


__all__ = [
    "OWNER_TABLE",
    "bootstrap_owner",
    "count_owners",
    "create_owner",
    "get_owner",
    "get_owner_by_key",
    "get_single_owner",
    "has_owner_key",
    "rotate_owner_key",
    "set_owner_key",
    "verify_owner_key",
]
