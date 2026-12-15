"""Supabase Storage private bucket operations.

Bucket: study-materials (private, the only bucket in the project)
Path convention: {owner_id}/{session_id}/{filename}
When no session is bound, a placeholder directory `_unassigned` is used and can be migrated later via move.

Key constraints:
  * The bucket must be private; no public URL is generated. Temporary downloads use signed URLs with an expiry.
  * The Streamlit Community Cloud local disk is unreliable, so files live only in Storage.
  * Upload order (Plan B): reserve capacity → upload object → write uploaded_files metadata;
    on failure delete the object and release the reservation (see services/file_service.py).
  * The 1 GB project total capacity is an **application-level limit**; this module only provides the means to read
    "real object sizes", while the actual quota decisions and accounting live in database/storage_repository.py.
"""

from __future__ import annotations

import logging
import re
import threading
import time
import uuid
from typing import Any, Iterable

from config.settings import ALLOWED_EXTENSIONS, get_settings
from database.supabase_client import RepositoryError, ValidationError, get_supabase_client

logger = logging.getLogger(__name__)

UNASSIGNED_DIR = "_unassigned"
MAX_FILENAME_LEN = 120
_SUSPICIOUS_CHARS = re.compile(r'[\x00-\x1f\x7f/\\<>:"|?*\r\n\t]')

#: Page size per level when listing directories recursively (Supabase caps limit; 100 is safest)
LIST_PAGE_SIZE = 100
#: Max pages per level, to prevent an infinite loop on an abnormal directory
LIST_MAX_PAGES = 200
#: Max recursion depth (owner/session/file is only 2 directory levels; leaves headroom)
LIST_MAX_DEPTH = 5


class StorageError(RepositoryError):
    """A Storage operation failed."""


class StorageNotFoundError(StorageError):
    """The object does not exist."""


class StorageQuotaExceededError(StorageError):
    """Not enough project capacity (the service layer raises this before calling Storage)."""


def _translate(exc: Exception, context: str) -> StorageError:
    message = str(getattr(exc, "message", "") or exc)
    status = getattr(exc, "statusCode", None) or getattr(exc, "status_code", None)
    lowered = message.lower()

    if status in (400, 404) or "not found" in lowered or "object not found" in lowered:
        return StorageNotFoundError(f"{context} failed: the object does not exist. {message}")
    if status == 403 or "permission" in lowered or "unauthorized" in lowered:
        return StorageError(
            f"{context} failed: no permission. Please confirm you are using the service_role key and that bucket study-materials is private. {message}"
        )
    if "duplicate" in lowered or "already exists" in lowered:
        return StorageError(f"{context} failed: an object with the same name already exists and overwrite is disabled. {message}")
    if "payload too large" in lowered or "exceeded the maximum allowed size" in lowered:
        return StorageError(f"{context} failed: the file exceeds the bucket's size limit. {message}")
    return StorageError(f"{context} failed: {message}")


def sanitize_filename(filename: str) -> str:
    """Sanitize the filename: strip directories, remove control and reserved characters, cap length.

    Unicode characters such as Chinese are allowed (Supabase object keys support UTF-8).
    """
    if not filename or not str(filename).strip():
        raise ValidationError("The filename must not be empty")

    name = str(filename).replace("\\", "/")
    name = name.rsplit("/", 1)[-1]  # prevent ../../ path traversal
    name = _SUSPICIOUS_CHARS.sub("_", name).strip(" .")

    if not name:
        raise ValidationError("The filename is empty after sanitization")

    stem, dot, ext = name.rpartition(".")
    if not dot:
        raise ValidationError(f"The filename is missing an extension: {filename!r}")
    stem = stem.strip(" ._") or "file"
    if len(stem) > MAX_FILENAME_LEN:
        stem = stem[:MAX_FILENAME_LEN]
    ext = ext.lower()

    return f"{stem}.{ext}"


def _extension_of(filename: str) -> str:
    _, dot, ext = filename.rpartition(".")
    if not dot or not ext:
        raise ValidationError(f"Cannot determine the extension: {filename!r}")
    return ext.lower()


def _sniff_matches(ext: str, data: bytes) -> bool:
    """Magic-number check, to prevent an .exe renamed to .pdf from slipping in."""
    if ext == "pdf":
        return data.startswith(b"%PDF-")
    if ext in {"docx", "pptx"}:
        # OOXML is essentially a zip
        return data.startswith(b"PK\x03\x04")
    if ext in {"txt", "md"}:
        # Plain text has no magic number; fall back to "not a binary executable/archive"
        return not (data.startswith(b"MZ") or data.startswith(b"\x7fELF"))
    return False


class FileStorage:
    """File operations wrapper for the private bucket."""

    def __init__(
        self,
        *,
        bucket: str | None = None,
        max_upload_bytes: int | None = None,
        allowed_extensions: dict[str, str] | None = None,
    ) -> None:
        settings = get_settings()
        settings.assert_ready()
        self.bucket = bucket or settings.bucket
        self.max_upload_bytes = max_upload_bytes or settings.max_upload_bytes
        self.allowed_extensions = allowed_extensions or dict(ALLOWED_EXTENSIONS)

    # -- internals --------------------------------------------------------
    @property
    def _bucket(self):
        return get_supabase_client().storage.from_(self.bucket)

    def _call(self, context: str, fn, *args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except Exception as exc:
            raise _translate(exc, context) from exc

    # -- validation -------------------------------------------------------
    def validate_file(self, filename: str, data: bytes) -> dict[str, Any]:
        """Validate type and size and return normalized info; raises ValidationError if invalid."""
        if not isinstance(data, (bytes, bytearray)):
            raise ValidationError("File content must be bytes")
        if len(data) == 0:
            raise ValidationError("File content is empty")
        if len(data) > self.max_upload_bytes:
            raise ValidationError(
                f"File too large: {len(data)} bytes > limit {self.max_upload_bytes} bytes"
            )

        safe_name = sanitize_filename(filename)
        ext = _extension_of(safe_name)
        if ext not in self.allowed_extensions:
            raise ValidationError(
                f"Unsupported file type .{ext}; allowed: {sorted(self.allowed_extensions)}"
            )
        if not _sniff_matches(ext, bytes(data[:16])):
            raise ValidationError(
                f"The file content does not match extension .{ext} (the extension may be forged)"
            )

        return {
            "original_filename": safe_name,
            "file_type": ext,
            "file_size": len(data),
            "content_type": self.allowed_extensions[ext],
        }

    def build_storage_path(
        self,
        owner_id: str,
        session_id: str | None,
        filename: str,
    ) -> str:
        owner = (owner_id or "").strip()
        if not owner or "/" in owner or "\\" in owner:
            raise ValidationError(f"Invalid owner_id: {owner_id!r}")
        folder = (session_id or UNASSIGNED_DIR).strip()
        if "/" in folder or "\\" in folder:
            raise ValidationError(f"Invalid session_id: {session_id!r}")
        return f"{owner}/{folder}/{sanitize_filename(filename)}"

    # -- basic operations -------------------------------------------------
    def upload_file(
        self,
        *,
        owner_id: str,
        session_id: str | None,
        filename: str,
        data: bytes,
        content_type: str | None = None,
        overwrite: bool = False,
    ) -> dict[str, Any]:
        """Upload a file and return storage info (no database record)."""
        info = self.validate_file(filename, data)
        storage_path = self.build_storage_path(owner_id, session_id, info["original_filename"])

        if not overwrite and self.file_exists(storage_path):
            storage_path = self._uniquify_path(storage_path)

        self._call(
            "upload file",
            self._bucket.upload,
            storage_path,
            bytes(data),
            {
                "content-type": content_type or info["content_type"],
                "upsert": "true" if overwrite else "false",
            },
        )
        logger.info("Uploaded %s (%d bytes)", storage_path, info["file_size"])

        return {
            "owner_id": owner_id,
            "session_id": session_id,
            "storage_path": storage_path,
            "bucket": self.bucket,
            **info,
        }

    def upload_to_path(
        self,
        storage_path: str,
        data: bytes,
        *,
        content_type: str | None = None,
        overwrite: bool = False,
    ) -> str:
        """Upload to a **given path** (the caller has already ensured the path is unique/reserved).

        Returns the actual object path written.
        """
        if not storage_path:
            raise ValidationError("storage_path must not be empty")
        self._call(
            "upload file",
            self._bucket.upload,
            storage_path,
            bytes(data),
            {
                "content-type": content_type or "application/octet-stream",
                "upsert": "true" if overwrite else "false",
            },
        )
        logger.info("Uploaded %s (%d bytes)", storage_path, len(data))
        return storage_path

    def download_file(self, storage_path: str) -> bytes:
        """Download the object content."""
        response = self._call("download file", self._bucket.download, storage_path)
        if isinstance(response, (bytes, bytearray)):
            return bytes(response)
        # Some versions return a file-like object or a response with .content
        content = getattr(response, "content", None)
        if content is not None:
            return bytes(content)
        raise StorageError(f"Download failed: unrecognized return type {type(response).__name__}")

    def delete_file(self, storage_path: str) -> bool:
        """Delete the object; returns False without raising if it does not exist (idempotent)."""
        if not self.file_exists(storage_path):
            return False
        response = self._call("delete file", self._bucket.remove, [storage_path])
        removed = response if isinstance(response, list) else getattr(response, "data", None) or []
        logger.info("Deleted %s (%d rows returned)", storage_path, len(removed) if removed else 0)
        invalidate_usage_cache()
        return True

    def file_exists(self, storage_path: str) -> bool:
        return self.get_file_metadata(storage_path) is not None

    def get_file_metadata(self, storage_path: str) -> dict[str, Any] | None:
        """Query the object metadata (from storage.objects); returns None if it does not exist."""
        storage_path = (storage_path or "").strip()
        if not storage_path:
            raise ValidationError("storage_path must not be empty")

        if "/" in storage_path:
            folder, name = storage_path.rsplit("/", 1)
        else:
            folder, name = "", storage_path

        try:
            entries = self._bucket.list(folder, {"search": name, "limit": 100})
        except Exception as exc:
            raise _translate(exc, f"query object metadata {storage_path}") from exc

        for entry in entries or []:
            entry_name = entry.get("name") if isinstance(entry, dict) else getattr(entry, "name", None)
            if entry_name == name:
                meta = dict(entry) if isinstance(entry, dict) else {"name": entry_name}
                meta.setdefault("storage_path", storage_path)
                meta.setdefault("bucket", self.bucket)
                return meta
        return None

    def list_files(self, prefix: str = "", limit: int = 100) -> list[dict[str, Any]]:
        """List objects under a prefix (directory)."""
        entries = self._call(
            f"list objects {prefix}",
            self._bucket.list,
            prefix,
            {"limit": max(1, min(int(limit), 1000))},
        )
        return [dict(e) if isinstance(e, dict) else vars(e) for e in entries or []]

    def create_signed_url(self, storage_path: str, *, expires_in: int = 60) -> str:
        """Create a short-lived signed URL. The only way to download from a private bucket externally."""
        expires_in = max(10, min(int(expires_in), 24 * 3600))
        response = self._call(
            "create signed URL",
            self._bucket.create_signed_url,
            storage_path,
            expires_in,
        )
        if isinstance(response, dict):
            url = response.get("signedURL") or response.get("signed_url") or ""
        else:
            url = getattr(response, "signedURL", "") or ""
        if not url:
            raise StorageError("Failed to create signed URL: empty response")
        return url

    # -- helpers ----------------------------------------------------------
    def _uniquify_path(self, storage_path: str) -> str:
        """Append a short random suffix when an object with the same name exists, to avoid overwriting the user's file."""
        folder, _, name = storage_path.rpartition("/")
        stem, dot, ext = name.rpartition(".")
        suffix = uuid.uuid4().hex[:8]
        candidate = f"{stem}_{suffix}.{ext}" if dot else f"{name}_{suffix}"
        return f"{folder}/{candidate}" if folder else candidate

    def ensure_unique_path(self, storage_path: str) -> str:
        """Public version of _uniquify_path: determine the final object path before upload (for capacity reservation)."""
        return storage_path if not self.file_exists(storage_path) else self._uniquify_path(storage_path)

    # -- usage statistics (real object sizes) -----------------------------
    def get_object_size(self, storage_path: str) -> int | None:
        """Read a single object's byte size; returns None if it does not exist.

        `bucket.info()` returns a `size` field (verified by testing), which is more reliable than scanning list().
        """
        storage_path = (storage_path or "").strip()
        if not storage_path:
            raise ValidationError("storage_path must not be empty")

        bucket = self._bucket
        info_fn = getattr(bucket, "info", None)
        if callable(info_fn):
            try:
                info = info_fn(storage_path) or {}
            except Exception as exc:  # noqa: BLE001
                if _is_not_found(exc):
                    return None
                raise _translate(exc, f"read object size {storage_path}") from exc
            size = _entry_size(info)
            return size if size is not None else 0

        meta = self.get_file_metadata(storage_path)
        return _entry_size(meta) if meta else None

    def list_objects_recursive(
        self,
        prefix: str = "",
        *,
        max_depth: int = LIST_MAX_DEPTH,
    ) -> list[dict[str, Any]]:
        """Recursively list **all objects** under a prefix (including subdirectories), returning [{path, size, ...}].

        Why recursion is needed: Storage's list returns only one level at a time, and at most about 100 entries per call,
        so directories must be expanded level by level with pagination to get the true total bytes.
        """
        objects: list[dict[str, Any]] = []
        self._walk(prefix or "", 0, max_depth, objects)
        return objects

    def _walk(
        self,
        prefix: str,
        depth: int,
        max_depth: int,
        out: list[dict[str, Any]],
    ) -> None:
        for entry in self._list_all(prefix):
            name = str(entry.get("name") or "")
            if not name:
                continue
            path = f"{prefix}/{name}" if prefix else name
            if _is_folder_entry(entry):
                if depth + 1 <= max_depth:
                    self._walk(path, depth + 1, max_depth, out)
                else:
                    logger.warning("Directory depth exceeds the limit; skipping: %s", path)
                continue
            size = _entry_size(entry)
            out.append(
                {
                    "path": path,
                    "size": int(size or 0),
                    "updated_at": _pick(entry, "updated_at", "updatedAt", "created_at"),
                }
            )

    def _list_all(self, prefix: str) -> Iterable[dict[str, Any]]:
        """Page through a whole directory by offset."""
        offset = 0
        for _ in range(LIST_MAX_PAGES):
            page = self._call(
                f"list objects {prefix or '/'}",
                self._bucket.list,
                prefix,
                {
                    "limit": LIST_PAGE_SIZE,
                    "offset": offset,
                    "sortBy": {"column": "name", "order": "asc"},
                },
            )
            entries = [_as_dict(e) for e in page or []]
            if not entries:
                return
            yield from entries
            if len(entries) < LIST_PAGE_SIZE:
                return
            offset += LIST_PAGE_SIZE
        logger.warning("Directory %s exceeded the pagination limit; the count may be incomplete", prefix)

    def usage_recursive(self, prefix: str = "") -> dict[str, Any]:
        """Return {object_count, total_bytes} (based on recursive listing)."""
        objects = self.list_objects_recursive(prefix)
        return {
            "object_count": len(objects),
            "total_bytes": sum(int(item.get("size") or 0) for item in objects),
        }


# ---------------------------------------------------------------------------
# Entry parsing helpers (support both dict and object return shapes)
# ---------------------------------------------------------------------------
_NOT_FOUND_MARKERS = ("not found", "object not found", "404")


def _as_dict(entry: Any) -> dict[str, Any]:
    if isinstance(entry, dict):
        return entry
    data = getattr(entry, "__dict__", None)
    return dict(data) if isinstance(data, dict) else {}


def _pick(entry: dict[str, Any], *names: str) -> Any:
    for name in names:
        if entry.get(name) is not None:
            return entry.get(name)
    return None


def _is_folder_entry(entry: dict[str, Any]) -> bool:
    """Folder entries have no id; file entries have an id."""
    if entry.get("id"):
        return False
    metadata = entry.get("metadata") or {}
    return not metadata and entry.get("name") is not None


def _entry_size(entry: dict[str, Any]) -> int | None:
    metadata = entry.get("metadata") or {}
    for source in (entry.get("size"), metadata.get("size"), metadata.get("contentLength")):
        if source is None:
            continue
        try:
            return int(source)
        except (TypeError, ValueError):
            continue
    return None


def _is_not_found(exc: Exception) -> bool:
    status = getattr(exc, "statusCode", None) or getattr(exc, "status_code", None)
    if status == 404:
        return True
    message = str(getattr(exc, "message", "") or exc).lower()
    return any(marker in message for marker in _NOT_FOUND_MARKERS)


# ---------------------------------------------------------------------------
# Usage cache (process-level, thread-safe; invalidated by the service layer after upload/delete)
# ---------------------------------------------------------------------------
class UsageCache:
    """A minimal TTL + key-value cache, so every Streamlit rerun does not scan the bucket."""

    def __init__(self, ttl_seconds: int = 60) -> None:
        self.ttl_seconds = max(0, int(ttl_seconds))
        self._data: dict[str, tuple[float, Any]] = {}
        self._lock = threading.Lock()

    def get(self, key: str) -> Any | None:
        if self.ttl_seconds <= 0:
            return None
        with self._lock:
            item = self._data.get(key)
        if item is None:
            return None
        stored_at, value = item
        if time.time() - stored_at > self.ttl_seconds:
            with self._lock:
                self._data.pop(key, None)
            return None
        return value

    def set(self, key: str, value: Any) -> None:
        if self.ttl_seconds <= 0:
            return
        with self._lock:
            self._data[key] = (time.time(), value)

    def invalidate(self, key: str | None = None) -> None:
        with self._lock:
            if key is None:
                self._data.clear()
            else:
                self._data.pop(key, None)


_usage_cache: UsageCache | None = None


def get_usage_cache() -> UsageCache:
    """Return the process-wide shared usage cache (TTL from STORAGE_USAGE_CACHE_SECONDS)."""
    global _usage_cache
    if _usage_cache is None:
        ttl = get_settings().storage_usage_cache_seconds
        _usage_cache = UsageCache(ttl_seconds=ttl)
    return _usage_cache


def invalidate_usage_cache() -> None:
    """Called after upload/delete so the next read recounts."""
    get_usage_cache().invalidate()


_default_storage: FileStorage | None = None


def get_storage() -> FileStorage:
    """Return the process-wide shared FileStorage."""
    global _default_storage
    if _default_storage is None:
        _default_storage = FileStorage()
    return _default_storage


__all__ = [
    "FileStorage",
    "LIST_MAX_DEPTH",
    "LIST_PAGE_SIZE",
    "StorageError",
    "StorageNotFoundError",
    "StorageQuotaExceededError",
    "UNASSIGNED_DIR",
    "UsageCache",
    "get_storage",
    "get_usage_cache",
    "invalidate_usage_cache",
    "sanitize_filename",
]
