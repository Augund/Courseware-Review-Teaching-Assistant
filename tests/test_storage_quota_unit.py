"""Phase 4 · Storage quota pure-logic tests (offline, no Supabase).

Run: python -m tests.test_storage_quota_unit

Coverage (all using fake storage/fake repository, zero network):
  * Capacity decision boundaries: equals remaining available / 1 byte over / per-file 50 MB limit;
  * Size formatting;
  * Upload order (reserve -> upload -> metadata -> commit) and failure compensations;
  * When Storage deletion fails, metadata must be kept;
  * Recursive statistics (multiple directories, pagination for > 100 entries);
  * Usage cache TTL and active invalidation.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from auth.models import OwnerContext  # noqa: E402
from services import file_service, storage_quota_service  # noqa: E402
from services.storage_quota_service import (  # noqa: E402
    Usage,
    evaluate,
    format_bytes,
)
from storage.file_storage import (  # noqa: E402
    LIST_PAGE_SIZE,
    FileStorage,
    StorageError,
    StorageQuotaExceededError,
    UsageCache,
)
from tests.harness import Harness  # noqa: E402

MB = 1024 * 1024
GB = 1024 * MB
CTX = OwnerContext(owner_id="unit-owner", device_id="unit-device", device_name="unit")
SESSION_ID = "11111111-2222-3333-4444-555555555555"


# ---------------------------------------------------------------------------
# Fake objects
# ---------------------------------------------------------------------------
class FakeBucket:
    """Simulates storage3 bucket: list returns one level + pagination; info returns size."""

    def __init__(self, tree: dict[str, list[dict[str, Any]]] | None = None) -> None:
        # directory -> entry list
        self.entries: dict[str, list[dict[str, Any]]] = tree or {}
        self.objects: dict[str, int] = {}

    def list(self, path: str | None = None, options: dict[str, Any] | None = None):
        options = options or {}
        items = list(self.entries.get(path or "", []))
        offset = int(options.get("offset") or 0)
        limit = int(options.get("limit") or 100)
        return items[offset : offset + limit]

    def info(self, path: str):
        if path not in self.objects:
            raise _NotFound(f"Object not found: {path}")
        return {"name": path.rsplit("/", 1)[-1], "size": self.objects[path], "id": "x"}

    def upload(self, path, data, options=None):
        self.objects[path] = len(data)
        return {"path": path}

    def download(self, path):
        return b"content"

    def remove(self, paths):
        removed = []
        for path in paths:
            if self.objects.pop(path, None) is not None:
                removed.append(path)
        return [{"name": p.rsplit("/", 1)[-1]} for p in removed]


class _NotFound(Exception):
    statusCode = 404


def _with_quota_doubles(fn) -> Any:
    """Run a piece of service-layer logic on fake repository / fake settings."""

    def wrapper():
        originals = (
            storage_quota_service._count_reserved_bytes,
            storage_quota_service.current_usage,
            storage_quota_service.reserve,
        )
        storage_quota_service.current_usage = lambda use_cache=True: Usage(
            total_bytes=GB, used_bytes=350 * MB
        )
        storage_quota_service._count_reserved_bytes = lambda: 0
        try:
            return fn()
        finally:
            (
                storage_quota_service._count_reserved_bytes,
                storage_quota_service.current_usage,
                storage_quota_service.reserve,
            ) = originals

    return wrapper


# ---------------------------------------------------------------------------
# Main flow
# ---------------------------------------------------------------------------
def main() -> int:
    h = Harness("Phase 4 · Storage quota pure logic")

    # ==================================================================
    h.section("[A1] Size formatting")
    h.assert_that("0 → 0 B", lambda: _eq(format_bytes(0), "0 B"))
    h.assert_that("512 → 512 B", lambda: _eq(format_bytes(512), "512 B"))
    h.assert_that("1536 → 1.5 KB", lambda: _eq(format_bytes(1536), "1.5 KB"))
    h.assert_that("350MB", lambda: _eq(format_bytes(350 * MB), "350 MB"))
    h.assert_that("1024MB → 1 GB", lambda: _eq(format_bytes(GB), "1 GB"))
    h.assert_that("50MB", lambda: _eq(format_bytes(50 * MB), "50 MB"))
    h.assert_that("None → 0 B", lambda: _eq(format_bytes(None), "0 B"))
    h.assert_that("Negative -> 0 B", lambda: _eq(format_bytes(-5), "0 B"))

    # ==================================================================
    h.section("[A2] Capacity decision boundaries")
    usage = Usage(total_bytes=GB, used_bytes=350 * MB)
    h.assert_that(
        "Allows 10 MB when 674 MB remains",
        lambda: _eq(evaluate(usage, 10 * MB, max_file_bytes=50 * MB).allowed, True),
    )
    h.assert_that(
        "Remaining space exactly equals file size -> allow",
        lambda: _eq(
            evaluate(
                Usage(total_bytes=GB, used_bytes=GB - 10 * MB),
                10 * MB,
                max_file_bytes=50 * MB,
            ).allowed,
            True,
        ),
    )
    h.assert_that(
        "1 byte over -> reject",
        lambda: _eq(
            evaluate(
                Usage(total_bytes=GB, used_bytes=GB - 10 * MB),
                10 * MB + 1,
                max_file_bytes=50 * MB,
            ).allowed,
            False,
        ),
    )
    h.assert_that(
        "Exceeds per-file 50 MB -> reject with message",
        lambda: _in(
            "per-file limit",
            evaluate(usage, 60 * MB, max_file_bytes=50 * MB).reason or "",
        ),
    )
    h.assert_that(
        "Empty file -> reject",
        lambda: _eq(evaluate(usage, 0, max_file_bytes=50 * MB).allowed, False),
    )
    h.assert_that(
        "Out-of-space message includes Please delete existing courseware",
        lambda: _in(
            "Please delete existing courseware",
            evaluate(Usage(total_bytes=GB, used_bytes=GB), 1, max_file_bytes=50 * MB).reason or "",
        ),
    )
    h.assert_that(
        "Mentions space held when uncommitted reservations exist",
        lambda: _in(
            "held by other uploads",
            evaluate(
                Usage(total_bytes=GB, used_bytes=GB - MB, reserved_bytes=MB),
                1,
                max_file_bytes=50 * MB,
            ).reason
            or "",
        ),
    )
    h.assert_that(
        "available = total - used - reserved",
        lambda: _eq(
            Usage(total_bytes=GB, used_bytes=100 * MB, reserved_bytes=50 * MB).available_bytes,
            GB - 150 * MB,
        ),
    )
    h.assert_that(
        "remaining is not negative",
        lambda: _eq(Usage(total_bytes=GB, used_bytes=GB + 1).remaining_bytes, 0),
    )

    # ==================================================================
    h.section("[A3] Recursive statistics (with pagination)")
    many = [
        {"name": f"f{i:03d}.txt", "id": str(i), "metadata": {"size": 10}}
        for i in range(LIST_PAGE_SIZE + 23)  # more than one page, to verify pagination
    ]
    tree = {
        "": [
            {"name": "owner-a", "id": None, "metadata": None},
            {"name": "owner-b", "id": None, "metadata": None},
        ],
        "owner-a": [
            {"name": "s1", "id": None, "metadata": None},
            {"name": "s2", "id": None, "metadata": None},
        ],
        "owner-a/s1": [{"name": "a.pdf", "id": "1", "metadata": {"size": 1000}}],
        "owner-a/s2": many,
        "owner-b": [{"name": "b.pdf", "id": "2", "metadata": {"size": 500}}],
    }
    fake = FakeBucket(tree)

    class _TestStorage(FileStorage):
        """Bypass __init__ (does not read secrets) and point _bucket at the fake object."""

        def __init__(self, bucket_proxy):  # noqa: D401 - test double
            self.bucket = "study-materials"
            self.max_upload_bytes = 50 * MB
            self.allowed_extensions = {"pdf": "application/pdf"}
            self._fake_proxy = bucket_proxy

        @property
        def _bucket(self):
            return self._fake_proxy

    storage = _TestStorage(fake)

    objects = storage.list_objects_recursive()
    h.assert_that(
        "Recursive statistics cover all objects (including across pages)",
        lambda: _eq(len(objects), 2 + LIST_PAGE_SIZE + 23),
    )
    h.assert_that(
        "Total bytes are correct",
        lambda: _eq(sum(o["size"] for o in objects), 1000 + 500 + (LIST_PAGE_SIZE + 23) * 10),
    )
    h.assert_that(
        "usage_recursive totals agree",
        lambda: _eq(
            storage.usage_recursive()["total_bytes"],
            1000 + 500 + (LIST_PAGE_SIZE + 23) * 10,
        ),
    )
    h.assert_that(
        "Counts only its own objects under the owner prefix",
        lambda: _eq(storage.usage_recursive("owner-a")["object_count"], 1 + LIST_PAGE_SIZE + 23),
    )
    h.assert_that(
        "Unknown prefix does not error",
        lambda: _eq(storage.usage_recursive("nobody")["total_bytes"], 0),
    )

    # ==================================================================
    h.section("[A4] Single object size and existence")
    fake.objects["owner-a/s1/a.pdf"] = 1000
    h.assert_that("info reads the size", lambda: _eq(storage.get_object_size("owner-a/s1/a.pdf"), 1000))
    h.assert_that(
        "Returns None for a missing object",
        lambda: _eq(storage.get_object_size("owner-a/s1/missing.pdf"), None),
    )

    # ==================================================================
    h.section("[A5] Usage cache")
    cache = UsageCache(ttl_seconds=60)
    cache.set("k", {"total_bytes": 1})
    h.assert_that("Cache hit", lambda: _eq(cache.get("k"), {"total_bytes": 1}))
    cache.invalidate("k")
    h.assert_that("Manual invalidation", lambda: _eq(cache.get("k"), None))
    cache.set("k", 2)
    cache.invalidate()
    h.assert_that("Invalidate all", lambda: _eq(cache.get("k"), None))
    h.assert_that(
        "TTL=0 does not cache",
        lambda: _eq((lambda c: (c.set("x", 1), c.get("x"))[1])(UsageCache(ttl_seconds=0)), None),
    )

    # ==================================================================
    h.section("[A6] Upload flow and failure compensation")
    _test_upload_flow(h)

    # ==================================================================
    h.section("[A7] Delete protection")
    _test_delete_flow(h)

    # ==================================================================
    h.section("[A8] Missing-migration detection and degradation")
    _test_missing_schema(h)

    return h.summary()


# ---------------------------------------------------------------------------
# Behavior when 0004 has not been run
# ---------------------------------------------------------------------------
def _test_missing_schema(h: Harness) -> None:
    from database import storage_repository
    from database.supabase_client import RepositoryError
    from services.storage_quota_service import QuotaDecision

    h.assert_that(
        "PGRST205 (table missing) is detected as a missing migration",
        lambda: _eq(
            storage_repository.is_missing_quota_schema(
                _pgrst_error(
                    "PGRST205",
                    "Could not find the table 'public.storage_reservations' in the schema cache",
                )
            ),
            True,
        ),
    )
    h.assert_that(
        "PGRST202 (function missing) is detected as a missing migration",
        lambda: _eq(
            storage_repository.is_missing_quota_schema(
                _pgrst_error("PGRST202", "Could not find the function public.reserve_storage_slot")
            ),
            True,
        ),
    )
    h.assert_that(
        "Ordinary network errors are not misclassified",
        lambda: _eq(storage_repository.is_missing_quota_schema(RuntimeError("connection reset")), False),
    )

    # check_upload gives a clear reason on statistics failure instead of crashing
    original = storage_quota_service.current_usage

    def boom(use_cache: bool = True):
        raise RepositoryError("count usage of bucket study-materials failed: function does not exist")

    storage_quota_service.current_usage = boom
    try:
        decision = storage_quota_service.check_upload(1024)
        h.assert_that("check_upload does not raise on statistics failure", lambda: _eq(decision.allowed, False))
        h.assert_that(
            "Message includes Unable to read storage usage",
            lambda: _in("Unable to read storage usage", decision.reason or ""),
        )
    finally:
        storage_quota_service.current_usage = original


class _PGRSTError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{{'code': '{code}', 'message': '{message}'}}")
        self.code = code
        self.message = message


def _pgrst_error(code: str, message: str) -> Exception:
    return _PGRSTError(code, message)


# ---------------------------------------------------------------------------
# Upload flow (fake Storage + fake repository)
# ---------------------------------------------------------------------------
class _FakeRepo:
    """A fake file_repository that records call order."""

    def __init__(self, *, fail_create: bool = False) -> None:
        self.fail_create = fail_create
        self.created: list[dict[str, Any]] = []

    def create_file_record(self, owner_id, filename, storage_path, file_type, size, session_id=None):
        if self.fail_create:
            raise RuntimeError("simulated database write failure")
        row = {
            "id": "file-1",
            "owner_id": owner_id,
            "original_filename": filename,
            "storage_path": storage_path,
            "file_type": file_type,
            "file_size": size,
            "session_id": session_id,
        }
        self.created.append(row)
        return row

    def save_extracted_text(self, owner_id, file_id, text):
        return {"id": file_id, "extracted_text": text}


class _FakeStorage:
    def __init__(self, *, fail_upload: bool = False) -> None:
        self.fail_upload = fail_upload
        self.uploaded: list[str] = []
        self.deleted: list[str] = []
        self.objects: dict[str, int] = {}

    # Minimal implementation of the FileStorage interface
    def validate_file(self, filename, data):
        if len(data) > 50 * MB:
            raise ValueError("File too large")
        return {
            "original_filename": filename,
            "file_type": "md",
            "file_size": len(data),
            "content_type": "text/markdown",
        }

    def build_storage_path(self, owner_id, session_id, filename):
        return f"{owner_id}/{session_id}/{filename}"

    def ensure_unique_path(self, path):
        return path

    def upload_to_path(self, path, data, *, content_type=None, overwrite=False):
        if self.fail_upload:
            raise StorageError("simulated upload failure")
        self.objects[path] = len(data)
        self.uploaded.append(path)
        return path

    def delete_file(self, path):
        self.deleted.append(path)
        return self.objects.pop(path, None) is not None

    def file_exists(self, path):
        return path in self.objects


def _test_upload_flow(h: Harness) -> None:
    import services.file_service as svc

    data = b"# hello" * 100

    # --- Success path -------------------------------------------------
    calls: list[str] = []
    storage = _FakeStorage()
    repo = _FakeRepo()
    reservation = storage_quota_service.Reservation(
        reservation_id="11111111-1111-1111-1111-111111111111",
        storage_path="p",
        size_bytes=len(data),
        bucket="study-materials",
    )

    def fake_reserve(size, *, owner_id, storage_path):
        calls.append(f"reserve:{size}")
        return reservation

    def fake_commit(res, file_id=None):
        calls.append(f"commit:{file_id}")
        return True

    def fake_release(res):
        calls.append("release")
        return True

    originals = (
        svc.get_storage,
        svc.file_repository,
        svc.storage_quota_service.reserve,
        svc.storage_quota_service.commit,
        svc.storage_quota_service.release,
        svc.require_session,
    )
    svc.get_storage = lambda: storage
    svc.file_repository = repo
    svc.storage_quota_service.reserve = fake_reserve
    svc.storage_quota_service.commit = fake_commit
    svc.storage_quota_service.release = fake_release
    svc.require_session = lambda session_id, ctx: {"id": session_id}
    try:
        record = svc.upload_courseware(CTX, SESSION_ID, "a.md", data, extract=False)
        h.assert_that("Successful upload returns metadata", lambda: _eq(record["id"], "file-1"))
        h.assert_that(
            "Order: reserve -> upload -> commit",
            lambda: _eq(calls, [f"reserve:{len(data)}", "commit:file-1"]),
        )
        h.assert_that("Object was actually written", lambda: _eq(len(storage.uploaded), 1))
        h.assert_that("Metadata records the same path", lambda: _eq(repo.created[0]["storage_path"], storage.uploaded[0]))

        # --- Insufficient capacity: reject without reserving, without touching Storage ---
        calls.clear()
        storage = _FakeStorage()
        repo = _FakeRepo()
        svc.get_storage = lambda: storage
        svc.file_repository = repo
        svc.storage_quota_service.reserve = lambda *a, **k: None
        h.expect(
            "Insufficient space raises StorageQuotaExceededError",
            lambda: svc.upload_courseware(CTX, SESSION_ID, "a.md", data, extract=False),
            StorageQuotaExceededError,
        )
        h.assert_that("No object uploaded when rejected", lambda: _eq(storage.uploaded, []))
        h.assert_that("No metadata written when rejected", lambda: _eq(repo.created, []))

        # --- Upload failure: release the reservation --------------------
        calls.clear()
        storage = _FakeStorage(fail_upload=True)
        repo = _FakeRepo()
        svc.get_storage = lambda: storage
        svc.file_repository = repo
        svc.storage_quota_service.reserve = fake_reserve
        h.expect(
            "Upload failure raises StorageError",
            lambda: svc.upload_courseware(CTX, SESSION_ID, "a.md", data, extract=False),
            StorageError,
        )
        h.assert_that("Upload failure releases the reservation", lambda: _in("release", calls))
        h.assert_that("Upload failure writes no metadata", lambda: _eq(repo.created, []))

        # --- Database write failure: delete object + release reservation --
        calls.clear()
        storage = _FakeStorage()
        repo = _FakeRepo(fail_create=True)
        svc.get_storage = lambda: storage
        svc.file_repository = repo
        h.expect(
            "Database write failure re-raises the original exception",
            lambda: svc.upload_courseware(CTX, SESSION_ID, "a.md", data, extract=False),
            RuntimeError,
        )
        h.assert_that("DB write failure deletes the uploaded object", lambda: _eq(len(storage.deleted), 1))
        h.assert_that("Object no longer exists after DB write failure", lambda: _eq(storage.objects, {}))
        h.assert_that("DB write failure releases the reservation", lambda: _in("release", calls))
        h.assert_that("No leftover metadata", lambda: _eq(repo.created, []))
    finally:
        (
            svc.get_storage,
            svc.file_repository,
            svc.storage_quota_service.reserve,
            svc.storage_quota_service.commit,
            svc.storage_quota_service.release,
            svc.require_session,
        ) = originals


# ---------------------------------------------------------------------------
# Delete flow
# ---------------------------------------------------------------------------
def _test_delete_flow(h: Harness) -> None:
    import services.file_service as svc

    class _MetaRepo:
        def __init__(self):
            self.deleted: list[str] = []

        def delete_file_metadata(self, owner_id, file_id):
            self.deleted.append(file_id)
            return True

    originals = (svc.get_storage, svc.file_repository, svc.require_file)
    try:
        row = {"id": "file-1", "storage_path": "owner/session/a.md", "original_filename": "a.md"}

        # Normal delete
        storage = _FakeStorage()
        storage.objects["owner/session/a.md"] = 10
        repo = _MetaRepo()
        svc.get_storage = lambda: storage
        svc.file_repository = repo
        svc.require_file = lambda file_id, ctx: row
        h.assert_that(
            "Normal delete returns True",
            lambda: _eq(svc.delete_courseware(CTX, "file-1"), True),
        )
        h.assert_that("Object is deleted", lambda: _eq(storage.deleted, ["owner/session/a.md"]))
        h.assert_that("Metadata is deleted", lambda: _eq(repo.deleted, ["file-1"]))

        # Storage delete failure (object still there) -> must keep metadata
        class _StubbornStorage(_FakeStorage):
            def delete_file(self, path):
                self.deleted.append(path)
                return False  # pretend it was not deleted

        storage = _StubbornStorage()
        storage.objects["owner/session/a.md"] = 10
        repo = _MetaRepo()
        svc.get_storage = lambda: storage
        svc.file_repository = repo
        h.expect(
            "Storage delete failure raises StorageError",
            lambda: svc.delete_courseware(CTX, "file-1"),
            StorageError,
        )
        h.assert_that("Metadata is kept on failure", lambda: _eq(repo.deleted, []))
    finally:
        svc.get_storage, svc.file_repository, svc.require_file = originals


# ---------------------------------------------------------------------------
# Assertion helpers
# ---------------------------------------------------------------------------
def _eq(actual, expected) -> None:
    assert actual == expected, f"Expected {expected!r}, got {actual!r}"


def _in(needle, haystack) -> None:
    assert needle in haystack, f"{needle!r} is not in {haystack!r}"


if __name__ == "__main__":
    sys.exit(main())
