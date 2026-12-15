"""Service layer for courseware upload/delete.

Order (Plan B: reserve first → upload → write metadata):
  1. Validate file size/type (single file ≤ 50 MB);
  2. Atomically **reserve** this file's bytes from the 1 GB project quota in the database (concurrency-safe);
  3. Upload the object to study-materials;
  4. Write uploaded_files metadata;
  5. Commit the reservation and invalidate the usage cache.
If any step fails: delete the uploaded object, release the reservation, and leave no database record.

Delete:
  * Delete the Storage object first and confirm with exists() that it is really gone;
  * If Storage deletion fails → **do not delete metadata** and raise, avoiding orphan files where
    "the object is still there but the record is gone";
  * Once deleted, delete the metadata and immediately invalidate the usage statistics.
"""

from __future__ import annotations

import logging
from typing import Any

from auth.guards import require_file, require_session
from auth.models import OwnerContext
from database import file_repository
from database.supabase_client import ValidationError
from services import storage_quota_service
from services.text_extraction import extract_text
from storage.file_storage import (
    StorageError,
    StorageQuotaExceededError,
    get_storage,
    invalidate_usage_cache,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Upload
# ---------------------------------------------------------------------------
def upload_courseware(
    ctx: OwnerContext,
    session_id: str,
    filename: str,
    data: bytes,
    *,
    extract: bool = True,
) -> dict[str, Any]:
    """Upload courseware and persist it, returning file metadata (including whether extracted_text was written).

    When capacity is insufficient this raises `StorageQuotaExceededError` (with a readable message),
    and neither an object nor a database record is left behind.
    """
    require_session(session_id, ctx)
    storage = get_storage()

    # 1) Validate (type / magic number / 50 MB per-file cap)
    info = storage.validate_file(filename, data)
    size_bytes = int(info["file_size"])

    # 2) Pre-select the object path, then atomically reserve (reject on failure without touching Storage)
    proposed_path = storage.build_storage_path(
        ctx.owner_id, session_id, info["original_filename"]
    )
    storage_path = storage.ensure_unique_path(proposed_path)

    reservation = storage_quota_service.reserve(
        size_bytes, owner_id=ctx.owner_id, storage_path=storage_path
    )
    if reservation is None:
        usage = _safe_usage()
        detail = (
            f"file {storage_quota_service.format_bytes(size_bytes)}, "
            f"currently available {storage_quota_service.format_bytes(usage.available_bytes)}"
            if usage is not None
            else f"file {storage_quota_service.format_bytes(size_bytes)}"
        )
        raise StorageQuotaExceededError(
            f"Not enough project storage space ({detail}). "
            "Please delete existing courseware first (in the sidebar's 'Uploaded Courseware') and try again."
        )

    uploaded = False
    try:
        # 3) Upload to the fixed path (already guaranteed unique; no suffix added by upload_file)
        storage.upload_to_path(
            storage_path, data, content_type=info["content_type"]
        )
        uploaded = True

        # 4) Metadata (the file only "exists" once this step succeeds)
        record = file_repository.create_file_record(
            ctx.owner_id,
            info["original_filename"],
            storage_path,
            info["file_type"],
            size_bytes,
            session_id=session_id,
        )

        # 5) Finalize: commit the reservation
        storage_quota_service.commit(reservation, record["id"])
        invalidate_usage_cache()

    except Exception:
        _compensate(storage, storage_path if uploaded else None)
        storage_quota_service.release(reservation)
        raise

    record = _extract_inline(ctx, record, info["original_filename"], data, extract=extract)
    return record


def _extract_inline(
    ctx: OwnerContext,
    record: dict[str, Any],
    filename: str,
    data: bytes,
    *,
    extract: bool,
) -> dict[str, Any]:
    """Extract text and write it back (a failure does not block upload; the outline stage retries)."""
    if not extract:
        return record
    try:
        text = extract_text(filename, data)
        if text.strip():
            record = file_repository.save_extracted_text(ctx.owner_id, record["id"], text)
            logger.info("Courseware extracted: %s (%d chars)", record["id"], len(text))
    except Exception as exc:  # noqa: BLE001
        logger.warning("Courseware text extraction failed (can retry later): %s", exc)
    return record


def _compensate(storage: Any, storage_path: str | None) -> None:
    """Roll back: delete the newly uploaded object (if any)."""
    if not storage_path:
        return
    try:
        storage.delete_file(storage_path)
        logger.info("Rolled back and deleted Storage object: %s", storage_path)
    except Exception as exc:  # noqa: BLE001
        logger.error("Failed to roll back Storage object (manual cleanup needed): %s %s", storage_path, exc)


def _safe_usage():
    try:
        return storage_quota_service.current_usage(use_cache=False)
    except Exception:  # noqa: BLE001
        return None


# ---------------------------------------------------------------------------
# Queries
# ---------------------------------------------------------------------------
def list_courseware(
    ctx: OwnerContext,
    *,
    session_id: str | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """List courseware (optionally filtered by session)."""
    if session_id:
        require_session(session_id, ctx)
    return file_repository.list_files(ctx.owner_id, session_id=session_id, limit=limit)


def count_courseware(ctx: OwnerContext) -> int:
    """Number of courseware files for the current Owner (for the storage panel)."""
    return len(file_repository.list_files(ctx.owner_id, limit=200))


def list_available_courseware(
    ctx: OwnerContext,
    *,
    session_id: str | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """Courseware the current Owner can attach to a review ("使用已上传课件" picker).

    Ownership is enforced through `ctx.owner_id` (and `require_session` when a session is given),
    newest first. Only metadata is returned — never the storage path or the extracted text.
    Without `session_id`, all files of the Owner are listed, so a file uploaded in another
    session can still be picked for the current conversation.
    """
    if session_id:
        require_session(session_id, ctx)
    rows = file_repository.list_files(ctx.owner_id, session_id=session_id, limit=limit)
    result: list[dict[str, Any]] = []
    for row in rows:
        result.append(
            {
                "id": row["id"],
                "original_filename": row.get("original_filename") or "Untitled file",
                "file_type": row.get("file_type") or "",
                "file_size": row.get("file_size"),
                "created_at": row.get("created_at"),
                "has_text": bool((row.get("extracted_text") or "").strip()),
                "session_id": row.get("session_id"),
            }
        )
    return result


def get_courseware(ctx: OwnerContext, file_id: str) -> dict[str, Any]:
    return require_file(file_id, ctx)


def download_courseware(ctx: OwnerContext, file_id: str) -> bytes:
    """Download by the storage_path recorded in the database; ownership is checked first."""
    row = require_file(file_id, ctx)
    return get_storage().download_file(row["storage_path"])


# ---------------------------------------------------------------------------
# Delete
# ---------------------------------------------------------------------------
def delete_courseware(ctx: OwnerContext, file_id: str) -> bool:
    """Delete courseware: delete the Storage object first (and confirm), then delete metadata.

    If Storage deletion fails, raises `StorageError` and **keeps** the metadata so it can be retried,
    keeping usage statistics and records consistent.
    """
    row = require_file(file_id, ctx)
    storage = get_storage()
    storage_path = row["storage_path"]

    removed = storage.delete_file(storage_path)
    if storage.file_exists(storage_path):
        raise StorageError(
            "Failed to delete the Storage object: the file still exists in storage; "
            "the database record was kept so it can be retried. Please try again later."
        )

    deleted = file_repository.delete_file_metadata(ctx.owner_id, file_id)
    invalidate_usage_cache()
    logger.info("Deleted courseware %s: object_deleted=%s metadata_deleted=%s", file_id, removed, deleted)
    return deleted


# ---------------------------------------------------------------------------
# Re-extraction
# ---------------------------------------------------------------------------
def reextract_text(ctx: OwnerContext, file_id: str) -> str:
    """Re-extract courseware text (for cases where the first extraction failed)."""
    row = require_file(file_id, ctx)
    data = get_storage().download_file(row["storage_path"])
    text = extract_text(row["original_filename"], data)
    if not text.strip():
        raise ValidationError("The courseware has no extractable text (it may be a scanned PDF)")
    file_repository.save_extracted_text(ctx.owner_id, file_id, text)
    return text


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------
def storage_summary(ctx: OwnerContext) -> dict[str, Any]:
    """Storage panel data; on failure raises a readable error that the UI degrades gracefully."""
    try:
        count = count_courseware(ctx)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Failed to count courseware: %s", exc)
        count = None
    return storage_quota_service.storage_summary(courseware_count=count)


def check_upload_size(size_bytes: int) -> str | None:
    """Pre-upload check; returns a message (None means the upload may proceed)."""
    return storage_quota_service.preflight_message(size_bytes)


__all__ = [
    "check_upload_size",
    "count_courseware",
    "delete_courseware",
    "download_courseware",
    "get_courseware",
    "list_available_courseware",
    "list_courseware",
    "reextract_text",
    "storage_summary",
    "upload_courseware",
]
