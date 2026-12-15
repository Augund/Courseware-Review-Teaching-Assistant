"""Resource ownership checks (the core of Phase 2 permissions).

Why this layer is needed:
  The server uses the service_role key, which **BYPASSRLS**; the database will not enforce ownership for us.
  So before every resource operation it must be explicitly verified that "this session / file / review belongs to
  the owner_id resolved from the current device's identity".

Conventions:
  * All functions take an OwnerContext and never accept an owner_id from the front end.
  * A missing resource and an unauthorized resource return the same error, preventing enumeration of others' data.
"""

from __future__ import annotations

from typing import Any

from auth.models import AuthRequiredError, OwnerContext, PermissionDeniedError
from database import chat_repository, file_repository, review_repository


def ensure_authenticated(ctx: OwnerContext | None) -> OwnerContext:
    """Confirm the context comes from a verified device."""
    if ctx is None or not ctx.authenticated:
        raise AuthRequiredError("A verified device identity is required")
    return ctx


def reject_foreign_owner(supplied_owner_id: Any, ctx: OwnerContext) -> None:
    """If the caller (front end) supplied an owner_id, it must match the server-resolved value.

    owner_id must never be decided by the front end; mismatched input is explicitly rejected here,
    making an "unauthorized attempt" a visible error instead of a silent failure.
    """
    ensure_authenticated(ctx)
    if supplied_owner_id is None:
        return
    if str(supplied_owner_id) != ctx.owner_id:
        raise PermissionDeniedError("owner_id does not match the server identity; access denied")


def require_session(session_id: str, ctx: OwnerContext) -> dict[str, Any]:
    """Confirm the session belongs to the current Owner and return the session row."""
    ensure_authenticated(ctx)
    row = chat_repository.get_session(session_id, ctx.owner_id, include_deleted=True)
    if row is None:
        raise PermissionDeniedError("The session does not exist or is not accessible")
    return row


def require_file(file_id: str, ctx: OwnerContext) -> dict[str, Any]:
    """Confirm the courseware metadata belongs to the current Owner and return the row."""
    ensure_authenticated(ctx)
    row = file_repository.get_file_metadata(file_id, ctx.owner_id)
    if row is None:
        raise PermissionDeniedError("The file does not exist or is not accessible")
    return row


def require_review(review_id: str, ctx: OwnerContext) -> dict[str, Any]:
    """Confirm the review record belongs to the current Owner and return the row."""
    ensure_authenticated(ctx)
    row = review_repository.get_review_record(ctx.owner_id, review_id=review_id)
    if row is None:
        raise PermissionDeniedError("The review record does not exist or is not accessible")
    return row


def require_storage_path(storage_path: str, ctx: OwnerContext) -> str:
    """Confirm the Storage object path is under the current Owner's directory.

    The path convention is {owner_id}/{session_id}/{filename}, so it must start with
    f"{owner_id}/"; path traversal such as .. is also rejected.
    """
    ensure_authenticated(ctx)
    path = (storage_path or "").strip()

    if not path:
        raise PermissionDeniedError("The file path is empty")
    if ".." in path or path.startswith("/"):
        raise PermissionDeniedError("The file path is invalid")
    if not path.startswith(f"{ctx.owner_id}/"):
        raise PermissionDeniedError("The file does not belong to the current Owner")
    return path


def require_session_message(message_row: dict[str, Any], ctx: OwnerContext) -> dict[str, Any]:
    """Confirm the message row belongs to the current Owner (defensive check, usually guaranteed by the query)."""
    ensure_authenticated(ctx)
    if message_row.get("owner_id") != ctx.owner_id:
        raise PermissionDeniedError("The message does not belong to the current Owner")
    return message_row


__all__ = [
    "ensure_authenticated",
    "reject_foreign_owner",
    "require_file",
    "require_review",
    "require_session",
    "require_session_message",
    "require_storage_path",
]
