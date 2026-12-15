"""Data access for chat_sessions / chat_messages.

Every function enforces owner_id: the server uses the service_role key, which bypasses RLS,
so "you can only see your own data" must be guaranteed by the filter conditions here.
"""

from __future__ import annotations

from typing import Any, Literal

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
    whitelist_fields,
)

SESSION_TABLE = "chat_sessions"
MESSAGE_TABLE = "chat_messages"

#: Fields allowed to be modified via update_session() (id / owner_id / created_at are forbidden)
SESSION_UPDATABLE = ("title", "current_stage", "status")

SESSION_STAGES = {"idle", "outline", "quiz", "awaiting_answers", "grading", "done"}
SESSION_STATUSES = {"active", "archived", "deleted"}

MESSAGE_ROLES = {"system", "user", "assistant", "tool"}
MESSAGE_TYPES = {"text", "outline", "quiz", "grading", "system_event"}


# ---------------------------------------------------------------------------
# Sessions
# ---------------------------------------------------------------------------
def create_session(
    owner_id: str,
    title: str | None = None,
    current_stage: str = "idle",
) -> dict[str, Any]:
    """Create a study session. The owner must already exist (foreign key requirement)."""
    owner_id = require_text(owner_id, "owner_id", max_len=128)
    title = require_text(title or "New study session", "title", max_len=200)
    if current_stage not in SESSION_STAGES:
        raise ValidationError(f"Invalid current_stage: {current_stage!r}")

    return insert_row(
        SESSION_TABLE,
        {"owner_id": owner_id, "title": title, "current_stage": current_stage},
        "create study session",
    )


def get_sessions(
    owner_id: str,
    *,
    status: Literal["active", "archived", "deleted"] | None = None,
    include_deleted: bool = False,
    limit: int = 50,
    offset: int = 0,
) -> list[dict[str, Any]]:
    """List an owner's sessions, newest updated_at first."""
    owner_id = require_text(owner_id, "owner_id", max_len=128)
    if status is not None and status not in SESSION_STATUSES:
        raise ValidationError(f"Invalid status: {status!r}")

    match: dict[str, Any] = {"owner_id": owner_id}
    neq: dict[str, Any] = {}
    if status is not None:
        match["status"] = status
    elif not include_deleted:
        neq["status"] = "deleted"

    limit = max(1, min(int(limit), 200))
    return fetch_rows(
        SESSION_TABLE,
        match,
        "list sessions",
        neq=neq or None,
        order_by="updated_at",
        descending=True,
        limit=limit,
        offset=max(0, int(offset)),
    )


def get_session(
    session_id: str,
    owner_id: str,
    *,
    include_deleted: bool = False,
) -> dict[str, Any] | None:
    """Get a single session by id; returns None if it belongs to another owner or is soft-deleted."""
    session_id = require_uuid(session_id, "session_id")
    owner_id = require_text(owner_id, "owner_id", max_len=128)

    row = fetch_one(
        SESSION_TABLE,
        {"id": session_id, "owner_id": owner_id},
        "query session",
    )
    if row is None:
        return None
    if not include_deleted and row.get("status") == "deleted":
        return None
    return row


def update_session(session_id: str, owner_id: str, **fields: Any) -> dict[str, Any]:
    """Update the session's mutable fields and return the updated row."""
    session_id = require_uuid(session_id, "session_id")
    owner_id = require_text(owner_id, "owner_id", max_len=128)
    payload = whitelist_fields(fields, SESSION_UPDATABLE, "update session")

    if "title" in payload:
        payload["title"] = require_text(payload["title"], "title", max_len=200)
    if "status" in payload and payload["status"] not in SESSION_STATUSES:
        raise ValidationError(f"Invalid status: {payload['status']!r}")
    if "current_stage" in payload and payload["current_stage"] not in SESSION_STAGES:
        raise ValidationError(f"Invalid current_stage: {payload['current_stage']!r}")

    rows = update_rows(
        SESSION_TABLE,
        payload,
        {"id": session_id, "owner_id": owner_id},
        "update session",
    )
    if not rows:
        raise NotFoundError(f"The session does not exist or does not belong to this owner: {session_id}")
    return rows[0]


def delete_session(session_id: str, owner_id: str, *, hard: bool = False) -> bool:
    """Delete a session.

    Soft delete (status='deleted') by default, because chat history and review records are often evidence
    and can be recovered after an accidental delete; only hard=True physically deletes (cascading messages and review records).
    """
    session_id = require_uuid(session_id, "session_id")
    owner_id = require_text(owner_id, "owner_id", max_len=128)
    match = {"id": session_id, "owner_id": owner_id}

    if hard:
        return delete_rows(SESSION_TABLE, match, "hard-delete session") > 0

    rows = update_rows(
        SESSION_TABLE,
        {"status": "deleted"},
        match,
        "soft-delete session",
    )
    return bool(rows)


# ---------------------------------------------------------------------------
# Messages
# ---------------------------------------------------------------------------
def save_message(
    owner_id: str,
    session_id: str,
    role: str,
    content: str,
    message_type: str = "text",
) -> dict[str, Any]:
    """Save a message. The session must belong to the same owner (double-guaranteed by the foreign key + explicit check)."""
    owner_id = require_text(owner_id, "owner_id", max_len=128)
    session_id = require_uuid(session_id, "session_id")

    if role not in MESSAGE_ROLES:
        raise ValidationError(f"Invalid role: {role!r}; allowed: {sorted(MESSAGE_ROLES)}")
    if message_type not in MESSAGE_TYPES:
        raise ValidationError(
            f"Invalid message_type: {message_type!r}; allowed: {sorted(MESSAGE_TYPES)}"
        )
    content = require_text(content, "content", max_len=2_000_000)

    # Confirm the session ownership first, so a message is not written into someone else's session
    if get_session(session_id, owner_id, include_deleted=True) is None:
        raise NotFoundError(f"The session does not exist or does not belong to this owner: {session_id}")

    return insert_row(
        MESSAGE_TABLE,
        {
            "owner_id": owner_id,
            "session_id": session_id,
            "role": role,
            "content": content,
            "message_type": message_type,
        },
        "save message",
    )


def get_messages(
    session_id: str,
    owner_id: str,
    *,
    limit: int | None = None,
    ascending: bool = True,
) -> list[dict[str, Any]]:
    """Get session messages in chronological order. Order is consistent across devices."""
    session_id = require_uuid(session_id, "session_id")
    owner_id = require_text(owner_id, "owner_id", max_len=128)

    rows = fetch_rows(
        MESSAGE_TABLE,
        {"session_id": session_id, "owner_id": owner_id},
        "query messages",
        order_by="created_at",
        descending=not ascending,
        limit=limit,
    )
    return rows


def delete_messages(session_id: str, owner_id: str) -> int:
    """Delete all messages in a session (only used for hard cleanup)."""
    session_id = require_uuid(session_id, "session_id")
    owner_id = require_text(owner_id, "owner_id", max_len=128)
    return delete_rows(
        MESSAGE_TABLE,
        {"session_id": session_id, "owner_id": owner_id},
        "delete session messages",
    )


__all__ = [
    "SESSION_UPDATABLE",
    "SESSION_STAGES",
    "SESSION_STATUSES",
    "MESSAGE_ROLES",
    "MESSAGE_TYPES",
    "create_session",
    "get_sessions",
    "get_session",
    "update_session",
    "delete_session",
    "save_message",
    "get_messages",
    "delete_messages",
]
