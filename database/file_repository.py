"""Data access for the uploaded_files table: courseware metadata.

The file body lives in the Supabase Storage private bucket; this module only deals with metadata.
See the module docstring of storage/file_storage.py for the upload/download/delete ordering conventions.
"""

from __future__ import annotations

from typing import Any

from config.settings import ALLOWED_EXTENSIONS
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

FILE_TABLE = "uploaded_files"

UPDATABLE_FIELDS = ("original_filename", "session_id", "file_type", "file_size", "extracted_text")

MAX_FILE_SIZE_BYTES = 50 * 1024 * 1024  # Kept in sync with the check in schema.sql


def _validate_file_type(file_type: str) -> str:
    ext = require_text(file_type, "file_type", max_len=10).lower().lstrip(".")
    if ext not in ALLOWED_EXTENSIONS:
        raise ValidationError(
            f"Invalid file_type: {ext!r}; allowed: {sorted(ALLOWED_EXTENSIONS)}"
        )
    return ext


def create_file_record(
    owner_id: str,
    original_filename: str,
    storage_path: str,
    file_type: str,
    file_size: int,
    *,
    session_id: str | None = None,
    extracted_text: str | None = None,
) -> dict[str, Any]:
    """Save courseware metadata.

    Must be called after the Storage upload succeeds; if this fails, the caller should roll back by deleting
    the Storage object, avoiding orphan files where "the object exists but the database has no record".
    """
    owner_id = require_text(owner_id, "owner_id", max_len=128)
    original_filename = require_text(original_filename, "original_filename", max_len=255)
    storage_path = require_text(storage_path, "storage_path", max_len=1024)
    file_type = _validate_file_type(file_type)

    try:
        size = int(file_size)
    except (TypeError, ValueError) as exc:
        raise ValidationError(f"file_size must be an integer; got {file_size!r}") from exc
    if size <= 0:
        raise ValidationError("file_size must be greater than 0")
    if size > MAX_FILE_SIZE_BYTES:
        raise ValidationError(f"file_size exceeds the limit ({MAX_FILE_SIZE_BYTES} bytes)")

    payload: dict[str, Any] = {
        "owner_id": owner_id,
        "original_filename": original_filename,
        "storage_path": storage_path,
        "file_type": file_type,
        "file_size": size,
    }
    if session_id is not None:
        payload["session_id"] = require_uuid(session_id, "session_id")
    if extracted_text is not None:
        payload["extracted_text"] = require_text(
            extracted_text, "extracted_text", max_len=2_000_000
        )

    return insert_row(FILE_TABLE, payload, "save file metadata")


def get_file_metadata(file_id: str, owner_id: str | None = None) -> dict[str, Any] | None:
    """Query metadata by file id.

    Passing owner_id is strongly recommended: service_role bypasses RLS, so omitting it gives up the ownership check.
    """
    match: dict[str, Any] = {"id": require_uuid(file_id, "file_id")}
    if owner_id is not None:
        match["owner_id"] = require_text(owner_id, "owner_id", max_len=128)
    return fetch_one(FILE_TABLE, match, "query file metadata")


def get_file_by_storage_path(
    storage_path: str,
    owner_id: str | None = None,
) -> dict[str, Any] | None:
    """Look up metadata by Storage object path."""
    match: dict[str, Any] = {
        "storage_path": require_text(storage_path, "storage_path", max_len=1024)
    }
    if owner_id is not None:
        match["owner_id"] = require_text(owner_id, "owner_id", max_len=128)
    return fetch_one(FILE_TABLE, match, "query file metadata by path")


def list_files(
    owner_id: str,
    *,
    session_id: str | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    """List an owner's courseware, newest first."""
    owner_id = require_text(owner_id, "owner_id", max_len=128)
    match: dict[str, Any] = {"owner_id": owner_id}
    if session_id is not None:
        match["session_id"] = require_uuid(session_id, "session_id")

    return fetch_rows(
        FILE_TABLE,
        match,
        "list file metadata",
        order_by="created_at",
        descending=True,
        limit=max(1, min(int(limit), 200)),
    )


def update_file_metadata(owner_id: str, file_id: str, **fields: Any) -> dict[str, Any]:
    """Update metadata (bind a session, write extracted text, etc.)."""
    owner_id = require_text(owner_id, "owner_id", max_len=128)
    file_id = require_uuid(file_id, "file_id")
    payload = whitelist_fields(fields, UPDATABLE_FIELDS, "update file metadata")

    if "file_type" in payload:
        payload["file_type"] = _validate_file_type(payload["file_type"])
    if "file_size" in payload:
        try:
            payload["file_size"] = int(payload["file_size"])
        except (TypeError, ValueError) as exc:
            raise ValidationError("file_size must be an integer") from exc
        if payload["file_size"] <= 0 or payload["file_size"] > MAX_FILE_SIZE_BYTES:
            raise ValidationError("file_size is out of the allowed range")
    if "session_id" in payload and payload["session_id"] is not None:
        payload["session_id"] = require_uuid(payload["session_id"], "session_id")
    if "extracted_text" in payload and payload["extracted_text"] is not None:
        payload["extracted_text"] = require_text(
            payload["extracted_text"], "extracted_text", max_len=2_000_000
        )

    rows = update_rows(
        FILE_TABLE,
        payload,
        {"id": file_id, "owner_id": owner_id},
        "update file metadata",
    )
    if not rows:
        raise NotFoundError(f"The file metadata does not exist or does not belong to this owner: {file_id}")
    return rows[0]


def save_extracted_text(owner_id: str, file_id: str, text: str) -> dict[str, Any]:
    """Write extracted text separately (reused by Phase 3 to avoid re-parsing PDFs)."""
    return update_file_metadata(owner_id, file_id, extracted_text=text)


def delete_file_metadata(owner_id: str, file_id: str) -> bool:
    """Physically delete metadata.

    Should only be called after the Storage object has been deleted, or to clean up leftover records from a failed upload.
    """
    owner_id = require_text(owner_id, "owner_id", max_len=128)
    file_id = require_uuid(file_id, "file_id")
    return delete_rows(
        FILE_TABLE,
        {"id": file_id, "owner_id": owner_id},
        "delete file metadata",
    ) > 0


__all__ = [
    "MAX_FILE_SIZE_BYTES",
    "create_file_record",
    "get_file_metadata",
    "get_file_by_storage_path",
    "list_files",
    "update_file_metadata",
    "save_extracted_text",
    "delete_file_metadata",
]
