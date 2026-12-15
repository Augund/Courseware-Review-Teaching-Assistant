"""Project storage capacity management (single bucket: study-materials).

Rules (matching the requirements):
  * Total size of all courseware in the project ≤ 1 GB (`STORAGE_TOTAL_MB`, default 1024);
  * Single uploaded file ≤ 50 MB (`MAX_UPLOAD_MB`, matching the bucket's file_size_limit);
  * Remaining space = total capacity − **actual used bytes** in Storage.

Source of used space (Plan A):
  `database.storage_repository.get_bucket_usage()` → the SQL function `storage_usage_total()`
  sums directly over `storage.objects`, so missing/stale local records cannot skew the count.

Concurrency control:
  Before writing, `reserve_slot()` claims this file's bytes in the database. When two devices upload
  at the same time, only one passes the "used + uncommitted reservations + this ≤ 1 GB" check.
  A failed/abandoned upload releases its reservation; expired reservations are reclaimed automatically
  by the next reservation.

Important: 1 GB is an **application-level limit**, not a Supabase official quota.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from config.settings import get_settings
from database import storage_repository
from storage.file_storage import get_usage_cache, get_storage, invalidate_usage_cache

logger = logging.getLogger(__name__)

MB = 1024 * 1024


class QuotaExceededError(RuntimeError):
    """Not enough project capacity; upload rejected."""


class FileTooLargeError(RuntimeError):
    """A single file exceeds the 50 MB limit."""


# ---------------------------------------------------------------------------
# Data models
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Usage:
    """A snapshot of storage usage at a point in time (bytes)."""

    total_bytes: int
    used_bytes: int
    reserved_bytes: int = 0
    object_count: int = 0

    @property
    def remaining_bytes(self) -> int:
        """At least 0; true remaining also subtracts uncommitted reservations."""
        return max(0, self.total_bytes - self.used_bytes)

    @property
    def available_bytes(self) -> int:
        """Bytes actually still available after subtracting uncommitted reservations."""
        return max(0, self.total_bytes - self.used_bytes - self.reserved_bytes)

    def as_dict(self) -> dict[str, int]:
        return {
            "total_bytes": self.total_bytes,
            "used_bytes": self.used_bytes,
            "reserved_bytes": self.reserved_bytes,
            "remaining_bytes": self.remaining_bytes,
            "available_bytes": self.available_bytes,
            "object_count": self.object_count,
        }


@dataclass(frozen=True)
class QuotaDecision:
    """Result of the pre-upload capacity check."""

    size_bytes: int
    allowed: bool
    reason: str | None = None
    usage: Usage | None = None


@dataclass(frozen=True)
class Reservation:
    """An already-claimed capacity slot."""

    reservation_id: str
    storage_path: str
    size_bytes: int
    bucket: str
    expires_at: Any = None

    @property
    def id(self) -> str:
        return self.reservation_id


# ---------------------------------------------------------------------------
# Formatting and pure calculations (testable offline)
# ---------------------------------------------------------------------------
def format_bytes(size: int | float | None) -> str:
    """Human-readable size: 0 B / 512 B / 1.5 KB / 350 MB / 1 GB."""
    try:
        value = float(size or 0)
    except (TypeError, ValueError):
        value = 0.0
    if value <= 0:
        return "0 B"
    if value < 1024:
        return f"{int(value)} B"
    if value < MB:
        return _trim(f"{value / 1024:.1f}", "KB")
    if value < 1024 * MB:
        return _trim(f"{value / MB:.1f}", "MB")
    return _trim(f"{value / (1024 * MB):.2f}", "GB")


def _trim(number: str, unit: str) -> str:
    """Strip redundant .0 / .00 so 1024 MB shows as 1 GB and 674 MB has no decimals."""
    text = number.rstrip("0").rstrip(".") if "." in number else number
    return f"{text} {unit}"


def evaluate(
    usage: Usage,
    size_bytes: int,
    *,
    max_file_bytes: int | None = None,
) -> QuotaDecision:
    """Pure calculation: whether a single file fits in the remaining space.

    Check order: non-positive size → exceeds per-file limit → exceeds available space.
    """
    if size_bytes <= 0:
        return QuotaDecision(size_bytes, False, "File content is empty; cannot upload", usage)

    limit = max_file_bytes if max_file_bytes is not None else get_settings().max_upload_bytes
    if size_bytes > limit:
        return QuotaDecision(
            size_bytes,
            False,
            f"File too large: {format_bytes(size_bytes)}; the per-file limit is {format_bytes(limit)}",
            usage,
        )

    if size_bytes > usage.available_bytes:
        if usage.reserved_bytes > 0:
            hint = (
                f"Not enough space: file {format_bytes(size_bytes)}, "
                f"currently available {format_bytes(usage.available_bytes)} "
                f"({format_bytes(usage.reserved_bytes)} of which is held by other uploads). "
            )
        else:
            hint = (
                f"Not enough space: file {format_bytes(size_bytes)}, "
                f"currently available {format_bytes(usage.available_bytes)}. "
            )
        return QuotaDecision(
            size_bytes,
            False,
            hint + "Please delete existing courseware first (in the sidebar's 'Uploaded Courseware') and try again.",
            usage,
        )

    return QuotaDecision(size_bytes, True, None, usage)


# ---------------------------------------------------------------------------
# Usage queries
# ---------------------------------------------------------------------------
def current_usage(*, use_cache: bool = True) -> Usage:
    """Read the current storage snapshot.

    * Used bytes / object count: real Storage statistics (with a 60-second cache);
    * Uncommitted reservations: bytes still valid in the reservation table (not cached, for accurate concurrency).
    """
    settings = get_settings()
    cache = get_usage_cache()
    cache_key = f"usage:{settings.bucket}"

    usage_row: dict[str, int] | None = None
    if use_cache:
        cached = cache.get(cache_key)
        if isinstance(cached, dict):
            usage_row = cached

    if usage_row is None:
        usage_row = storage_repository.get_bucket_usage(settings.bucket)
        cache.set(cache_key, usage_row)

    reserved = _count_reserved_bytes()

    return Usage(
        total_bytes=settings.storage_total_bytes,
        used_bytes=int(usage_row.get("total_bytes") or 0),
        reserved_bytes=reserved,
        object_count=int(usage_row.get("object_count") or 0),
    )


def _count_reserved_bytes() -> int:
    """Bytes held by valid uncommitted reservations (global, regardless of Owner).

    This is part of the **global 1 GB quota**, so it must be counted across Owners;
    the specific query is done by the repository's `sum_active_reservations()`.
    """
    try:
        return int(storage_repository.sum_active_reservations())
    except Exception:  # noqa: BLE001 - if the reservation table is unreadable, fall back to 0
        logger.debug("Failed to read the reservation table; treating uncommitted reservations as 0", exc_info=True)
        return 0


def check_upload(size_bytes: int) -> QuotaDecision:
    """Pre-upload check (read-only, no reservation). Used by the UI for early warnings."""
    settings = get_settings()
    try:
        usage = current_usage()
    except Exception as exc:  # noqa: BLE001
        logger.warning("Failed to read storage usage: %s", exc)
        return QuotaDecision(size_bytes, False, f"Unable to read storage usage: {exc}", None)
    return evaluate(usage, size_bytes, max_file_bytes=settings.max_upload_bytes)


def reserve(size_bytes: int, *, owner_id: str, storage_path: str) -> Reservation | None:
    """Atomic reservation. Returns None when capacity is insufficient."""
    settings = get_settings()
    row = storage_repository.reserve_slot(
        owner_id,
        settings.bucket,
        storage_path,
        size_bytes,
        settings.storage_total_bytes,
        ttl_seconds=settings.storage_reservation_ttl_seconds,
    )
    if row is None:
        return None
    reservation = Reservation(
        reservation_id=str(row["id"]),
        storage_path=storage_path,
        size_bytes=int(size_bytes),
        bucket=settings.bucket,
        expires_at=row.get("expires_at"),
    )
    logger.info(
        "Capacity reserved: %s %s (%s)", reservation.reservation_id, storage_path, format_bytes(size_bytes)
    )
    return reservation


def commit(reservation: Reservation | None, file_id: str | None = None) -> bool:
    """Mark the reservation as successfully committed."""
    if reservation is None:
        return False
    ok = storage_repository.commit_reservation(reservation.reservation_id, file_id)
    invalidate_usage_cache()
    return ok


def release(reservation: Reservation | None) -> bool:
    """Release the reservation (called on failure/cancel; idempotent)."""
    if reservation is None:
        return False
    try:
        ok = storage_repository.release_reservation(reservation.reservation_id)
    except Exception as exc:  # noqa: BLE001 - a release failure must not mask the original error
        logger.error("Failed to release capacity reservation (will be reclaimed when it expires): %s", exc)
        return False
    finally:
        invalidate_usage_cache()
    return ok


# ---------------------------------------------------------------------------
# UI display
# ---------------------------------------------------------------------------
def storage_summary(*, courseware_count: int | None = None) -> dict[str, Any]:
    """All the numbers the sidebar / courseware management area needs."""
    settings = get_settings()
    usage = current_usage()
    percent = (usage.used_bytes / usage.total_bytes * 100) if usage.total_bytes else 0.0

    return {
        **usage.as_dict(),
        "total_mb": settings.storage_total_mb,
        "max_upload_mb": settings.max_upload_mb,
        "percent": round(min(max(percent, 0.0), 100.0), 1),
        "courseware_count": courseware_count,
        "bucket": settings.bucket,
        "used_label": format_bytes(usage.used_bytes),
        "remaining_label": format_bytes(usage.available_bytes),
        "total_label": format_bytes(usage.total_bytes),
        "max_upload_label": format_bytes(settings.max_upload_bytes),
        "reserved_label": format_bytes(usage.reserved_bytes),
    }


def preflight_message(size_bytes: int) -> str | None:
    """One-line pre-upload message for the user; returns None when everything is fine."""
    decision = check_upload(size_bytes)
    return None if decision.allowed else decision.reason


__all__ = [
    "FileTooLargeError",
    "QuotaDecision",
    "QuotaExceededError",
    "Reservation",
    "Usage",
    "check_upload",
    "commit",
    "current_usage",
    "evaluate",
    "format_bytes",
    "preflight_message",
    "release",
    "reserve",
    "storage_summary",
]
