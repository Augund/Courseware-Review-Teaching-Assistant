"""Service layer for sessions and messages (the UI's only entry point).

Why another layer:
  * The UI should not assemble repository calls directly, nor decide ownership itself;
  * Every function goes through `auth.guards`, ensuring owner isolation;
  * Swapping the storage implementation later only requires changing this file.
"""

from __future__ import annotations

import logging

from auth.guards import require_session
from auth.models import OwnerContext
from database import chat_repository
from database.supabase_client import ValidationError

logger = logging.getLogger(__name__)


def list_sessions(ctx: OwnerContext, *, limit: int = 50) -> list[dict]:
    """Sessions of the current Owner (soft-deleted ones excluded)."""
    return chat_repository.get_sessions(ctx.owner_id, limit=limit)


def get_session(ctx: OwnerContext, session_id: str) -> dict:
    return require_session(session_id, ctx)


def create_session(ctx: OwnerContext, title: str | None = None) -> dict:
    return chat_repository.create_session(ctx.owner_id, title=title or "New study session")


def rename_session(ctx: OwnerContext, session_id: str, title: str) -> dict:
    require_session(session_id, ctx)
    return chat_repository.update_session(session_id, ctx.owner_id, title=title)


def archive_session(ctx: OwnerContext, session_id: str) -> dict:
    require_session(session_id, ctx)
    return chat_repository.update_session(session_id, ctx.owner_id, status="archived")


def delete_session(ctx: OwnerContext, session_id: str) -> bool:
    """Delete a session (soft delete; chat history can be restored)."""
    require_session(session_id, ctx)
    return chat_repository.delete_session(session_id, ctx.owner_id)


def list_messages(
    ctx: OwnerContext, session_id: str, *, limit: int | None = None
) -> list[dict]:
    require_session(session_id, ctx)
    return chat_repository.get_messages(session_id, ctx.owner_id, limit=limit)


def add_message(
    ctx: OwnerContext,
    session_id: str,
    role: str,
    content: str,
    message_type: str = "text",
) -> dict:
    """Append a chat message.

    Empty content is skipped directly (avoids polluting history when the model returns an empty string).
    """
    content = (content or "").strip()
    if not content:
        raise ValidationError("Message content is empty")
    require_session(session_id, ctx)
    return chat_repository.save_message(
        ctx.owner_id, session_id, role, content, message_type
    )


def try_add_message(
    ctx: OwnerContext,
    session_id: str,
    role: str,
    content: str,
    message_type: str = "text",
) -> dict | None:
    """Append a message, but only log on failure (does not block the main flow)."""
    try:
        return add_message(ctx, session_id, role, content, message_type)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Failed to save message: %s", exc)
        return None


__all__ = [
    "add_message",
    "archive_session",
    "create_session",
    "delete_session",
    "get_session",
    "list_messages",
    "list_sessions",
    "rename_session",
    "try_add_message",
]
