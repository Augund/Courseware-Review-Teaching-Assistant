"""Phase 4 · Single-bucket project capacity (real Supabase).

Run: python -m tests.test_storage_quota

Prerequisite: run database/migrations/0004_storage_quota.sql in the Supabase SQL Editor first
      If not run, this test prints a clear message and exits with code 2 (not counted as a failure).

Coverage:
  [1] Storage statistics: SQL function / recursive listing / config all agree
  [2] A single 20-48 MB file uploads successfully and is accounted correctly
  [3] A single file over 50 MB is rejected (no object, no record)
  [4] Insufficient project space is rejected (no object, no record, reservation released)
  [5] The exact-fill boundary is allowed
  [6] Space decreases immediately after deletion
  [7] Metadata is kept when Storage deletion fails
  [8] Concurrent reservations do not oversell
  [9] Cross-Owner isolation
 [10] Crash mid-upload: reservations are reclaimed automatically after expiry
"""

from __future__ import annotations

import io
import sys
import uuid
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from auth.models import OwnerContext  # noqa: E402
from config.settings import get_settings  # noqa: E402
from database import file_repository, storage_repository  # noqa: E402
from database.supabase_client import get_supabase_client  # noqa: E402
from services import file_service, storage_quota_service  # noqa: E402
from services.storage_quota_service import MB, format_bytes  # noqa: E402
from storage.file_storage import (  # noqa: E402
    StorageError,
    StorageQuotaExceededError,
    get_storage,
    invalidate_usage_cache,
)
from tests.harness import Harness  # noqa: E402

SESSION_TITLE = "[TEST] Capacity management"
UPLOADED: list[tuple[str, str]] = []  # (owner_id, storage_path)


# ---------------------------------------------------------------------------
def main() -> int:
    h = Harness("Phase 4 · Single-bucket project capacity")

    if not _require_quota_schema(h):
        return 2

    settings = get_settings()
    print(
        f"       bucket={settings.bucket} total={settings.storage_total_mb:g}MB "
        f"per-file limit={settings.max_upload_mb:g}MB"
    )

    ctx, owner_id = h.check("Create Owner A + device", _make_ctx) or (None, None)
    if ctx is None:
        return h.summary()
    ctx_b, owner_b = h.check("Create Owner B + device", _make_ctx) or (None, None)
    if ctx_b is None:
        _cleanup([owner_id])
        return h.summary()

    try:
        session = h.check(
            "Create Owner A session",
            lambda: __import__("database.chat_repository", fromlist=["x"]).create_session(
                owner_id, title=SESSION_TITLE
            ),
        )
        if session is None:
            return h.summary()
        session_id = session["id"]

        # ==================================================================
        h.section("[1] Storage statistics consistency")
        invalidate_usage_cache()
        bucket_usage = h.check(
            "storage_usage_total() is available",
            lambda: storage_repository.get_bucket_usage(settings.bucket),
        )
        recursive = h.check(
            "Recursive listing statistics are available",
            lambda: get_storage().usage_recursive(),
        )
        if bucket_usage is not None and recursive is not None:
            h.assert_that(
                "SQL statistics and recursive listing byte counts agree",
                lambda: _eq(bucket_usage["total_bytes"], recursive["total_bytes"]),
            )
            h.assert_that(
                "SQL statistics and recursive listing object counts agree",
                lambda: _eq(bucket_usage["object_count"], recursive["object_count"]),
            )
            print(
                f"       Measured: {bucket_usage['object_count']} objects / "
                f"{format_bytes(bucket_usage['total_bytes'])}"
            )

        usage = h.check("current_usage() returns a snapshot", lambda: storage_quota_service.current_usage())
        if usage is not None:
            h.assert_that(
                "Total capacity is 1 GB",
                lambda: _eq(usage.total_bytes, 1024 * MB),
            )
            h.assert_that(
                "Used = real Storage bytes",
                lambda: _eq(usage.used_bytes, bucket_usage["total_bytes"] if bucket_usage else -1),
            )

        summary = h.check("storage_summary() is renderable", lambda: file_service.storage_summary(ctx))
        if summary is not None:
            h.assert_that(
                "Summary contains all display fields",
                lambda: _all_true(
                    key in summary
                    for key in (
                        "total_label",
                        "used_label",
                        "remaining_label",
                        "max_upload_label",
                        "percent",
                        "courseware_count",
                    )
                ),
            )
            h.assert_that(
                "Per-file limit displays as 50 MB",
                lambda: _eq(summary["max_upload_label"], "50 MB"),
            )

        before = storage_quota_service.current_usage().used_bytes

        # ==================================================================
        h.section("[2] Normal upload and accounting")
        payload = _md_payload(20 * MB)
        record = h.check(
            "Upload 20 MB courseware",
            lambda: file_service.upload_courseware(ctx, session_id, "big-20mb.md", payload),
        )
        if record is not None:
            UPLOADED.append((owner_id, record["storage_path"]))
            h.assert_that(
                "Metadata file_size equals the real size",
                lambda: _eq(record["file_size"], len(payload)),
            )
            h.assert_that(
                "Object size in Storage matches",
                lambda: _eq(get_storage().get_object_size(record["storage_path"]), len(payload)),
            )
            invalidate_usage_cache()
            after = storage_quota_service.current_usage()
            h.assert_that(
                "Used space increases by the file size",
                lambda: _eq(after.used_bytes - before, len(payload)),
            )
            h.assert_that(
                "Courseware count +1",
                lambda: _gt(file_service.count_courseware(ctx), 0),
            )

        # ==================================================================
        h.section("[3] Single file over 50 MB is rejected")
        too_big = _md_payload(51 * MB)
        h.expect(
            "51 MB upload is rejected",
            lambda: file_service.upload_courseware(ctx, session_id, "too-big.md", too_big),
            Exception,
        )
        h.assert_that(
            "Rejected file is not written to Storage",
            lambda: _eq(get_storage().get_object_size(f"{owner_id}/{session_id}/too-big.md"), None),
        )
        h.assert_that(
            "Rejected file has no database record",
            lambda: _eq(
                file_repository.get_file_by_storage_path(
                    f"{owner_id}/{session_id}/too-big.md", owner_id
                ),
                None,
            ),
        )

        # ==================================================================
        h.section("[4] Insufficient project space is rejected")
        current = storage_quota_service.current_usage()
        # Give only "used + 1 byte" of quota: no non-empty file fits
        tiny_total = current.used_bytes + 1
        old_total = settings.storage_total_bytes
        _patch_total(tiny_total)
        try:
            invalidate_usage_cache()
            h.expect(
                "1 MB upload when 1 byte remains is rejected",
                lambda: file_service.upload_courseware(
                    ctx, session_id, "reject.md", _md_payload(1 * MB)
                ),
                StorageQuotaExceededError,
            )
            h.assert_that(
                "No object when rejected",
                lambda: _eq(
                    get_storage().get_object_size(f"{owner_id}/{session_id}/reject.md"), None
                ),
            )
            h.assert_that(
                "No record when rejected",
                lambda: _eq(
                    file_repository.get_file_by_storage_path(
                        f"{owner_id}/{session_id}/reject.md", owner_id
                    ),
                    None,
                ),
            )
            h.assert_that(
                "No leftover reservation after rejection",
                lambda: _eq(_active_reservations(owner_id), 0),
            )
        finally:
            _patch_total(old_total)
            invalidate_usage_cache()

        # ==================================================================
        h.section("[5] Exact-fill boundary")
        current = storage_quota_service.current_usage()
        edge_payload = _md_payload(2 * MB)
        edge_total = current.used_bytes + len(edge_payload)  # exact to the byte
        _patch_total(edge_total)
        try:
            invalidate_usage_cache()
            edge_record = h.check(
                "Upload allowed when remaining space exactly equals file size",
                lambda: file_service.upload_courseware(
                    ctx, session_id, "edge.md", edge_payload
                ),
            )
            if edge_record is not None:
                UPLOADED.append((owner_id, edge_record["storage_path"]))
                invalidate_usage_cache()
                h.assert_that(
                    "Used = total capacity after upload",
                    lambda: _eq(
                        storage_quota_service.current_usage().used_bytes,
                        edge_total,
                    ),
                )
                h.assert_that(
                    "Remaining space is 0",
                    lambda: _eq(storage_quota_service.current_usage().available_bytes, 0),
                )
                h.expect(
                    "1 more byte is also rejected",
                    lambda: file_service.upload_courseware(
                        ctx, session_id, "one-byte.md", b"x"
                    ),
                    StorageQuotaExceededError,
                )
        finally:
            _patch_total(old_total)
            invalidate_usage_cache()

        # ==================================================================
        h.section("[6] Space decreases immediately after deleting courseware")
        if record is not None:
            before_delete = storage_quota_service.current_usage().used_bytes
            size = record["file_size"]
            h.check("Delete 20 MB courseware", lambda: file_service.delete_courseware(ctx, record["id"]))
            h.assert_that(
                "Object is deleted",
                lambda: _eq(get_storage().get_object_size(record["storage_path"]), None),
            )
            h.assert_that(
                "Database record is deleted",
                lambda: _eq(file_repository.get_file_metadata(record["id"], owner_id), None),
            )
            after_delete = storage_quota_service.current_usage(use_cache=False).used_bytes
            h.assert_that(
                "Used space decreases by the file size",
                lambda: _eq(before_delete - after_delete, size),
            )
            if (owner_id, record["storage_path"]) in UPLOADED:
                UPLOADED.remove((owner_id, record["storage_path"]))

        # ==================================================================
        h.section("[7] Metadata is kept when Storage deletion fails")
        keep = h.check(
            "Upload courseware for testing delete failure",
            lambda: file_service.upload_courseware(
                ctx, session_id, "keep-me.md", _md_payload(1 * MB)
            ),
        )
        if keep is not None:
            UPLOADED.append((owner_id, keep["storage_path"]))

            class _StubbornStorage:
                """Wrap the real Storage so delete_file claims failure while the object still exists."""

                def __init__(self, inner):
                    self._inner = inner

                def __getattr__(self, name):
                    return getattr(self._inner, name)

                def delete_file(self, path):
                    return False  # simulate deletion not taking effect

                def file_exists(self, path):
                    return True  # object still exists

            original_get_storage = file_service.get_storage
            file_service.get_storage = lambda: _StubbornStorage(original_get_storage())
            try:
                h.expect(
                    "Storage delete failure raises StorageError",
                    lambda: file_service.delete_courseware(ctx, keep["id"]),
                    StorageError,
                )
            finally:
                file_service.get_storage = original_get_storage
            h.assert_that(
                "Metadata still exists on failure",
                lambda: _truthy(file_repository.get_file_metadata(keep["id"], owner_id)),
            )
            h.assert_that(
                "Object still exists on failure",
                lambda: _truthy(get_storage().get_object_size(keep["storage_path"])),
            )
            h.check("Delete succeeds after restore", lambda: file_service.delete_courseware(ctx, keep["id"]))
            if (owner_id, keep["storage_path"]) in UPLOADED:
                UPLOADED.remove((owner_id, keep["storage_path"]))

        # ==================================================================
        h.section("[8] Concurrent reservations do not oversell")
        invalidate_usage_cache()
        current = storage_quota_service.current_usage(use_cache=False)
        old_total = settings.storage_total_bytes
        # Leave only 3 MB of quota, then concurrently grab 10 x 1 MB reservations
        race_total = current.used_bytes + 3 * MB
        _patch_total(race_total)
        granted: list[Any] = []
        try:
            results = _concurrent_reserve(
                ctx,
                [
                    f"{owner_id}/{session_id}/race-{uuid.uuid4().hex[:6]}.md"
                    for _ in range(10)
                ],
                1 * MB,
                race_total,
            )
            granted = [r for r in results if r is not None]
            h.assert_that(
                "Concurrent grab for 3 MB quota succeeds exactly 3 times",
                lambda: _eq(len(granted), 3),
            )
        finally:
            for res in granted:
                storage_repository.release_reservation(res["id"])
            _patch_total(old_total)
            invalidate_usage_cache()

        # ==================================================================
        h.section("[9] Cross-Owner isolation")
        a_only = h.check(
            "Owner A uploads another courseware file",
            lambda: file_service.upload_courseware(ctx, session_id, "a-only.md", _md_payload(1 * MB)),
        )
        if a_only is not None:
            UPLOADED.append((owner_id, a_only["storage_path"]))
            h.expect(
                "Owner B cannot delete Owner A courseware",
                lambda: file_service.delete_courseware(ctx_b, a_only["id"]),
                Exception,
            )
            h.assert_that(
                "Object still exists after the unauthorized delete",
                lambda: _eq(get_storage().get_object_size(a_only["storage_path"]), a_only["file_size"]),
            )
        h.assert_that(
            "Owner B cannot see Owner A courseware",
            lambda: _eq(file_repository.list_files(owner_b), []),
        )

        # ==================================================================
        h.section("[10] Expired reservations are reclaimed automatically")
        invalidate_usage_cache()
        current = storage_quota_service.current_usage(use_cache=False)
        one_mb = 1 * MB
        # Budget = used + 1 MB: fits only one 1 MB file.
        # If the expired reservation were still counted, the second reservation below would fail.
        budget_total = current.used_bytes + one_mb

        expired = storage_repository.reserve_slot(
            owner_id,
            settings.bucket,
            f"{owner_id}/{session_id}/expired.md",
            one_mb,
            budget_total,
            ttl_seconds=60,
        )
        h.assert_that("Can reserve before expiry", lambda: _truthy(expired))
        if expired is not None:
            # Grab the same quota again while still valid -> must be rejected
            blocked = storage_repository.reserve_slot(
                owner_id,
                settings.bucket,
                f"{owner_id}/{session_id}/blocked.md",
                one_mb,
                budget_total,
                ttl_seconds=60,
            )
            h.assert_that(
                "Second request within the reservation validity is rejected (quota is really held)",
                lambda: _eq(blocked is None, True),
            )
            h.assert_that(
                "Valid reservation is included in storage_reserved_total",
                lambda: _eq(storage_repository.sum_active_reservations(), one_mb),
            )

            # After forcing expiry it should be reclaimed automatically
            _force_expire(expired["id"])
            h.assert_that(
                "storage_reserved_total returns to zero after expiry",
                lambda: _eq(storage_repository.sum_active_reservations(), 0),
            )

            squeezed = storage_repository.reserve_slot(
                owner_id,
                settings.bucket,
                f"{owner_id}/{session_id}/squeeze.md",
                one_mb,
                budget_total,
                ttl_seconds=60,
            )
            h.assert_that(
                "Quota is available after the expired reservation is reclaimed",
                lambda: _eq(squeezed is not None, True),
            )
            if squeezed is not None:
                storage_repository.release_reservation(squeezed["id"])

            h.assert_that(
                "Expired reservation status becomes released",
                lambda: _eq(_reservation_status(expired["id"]), "released"),
            )

    finally:
        h.section("[Cleanup]")
        h.check("Delete test objects", lambda: _purge_objects())
        h.check("Clean up test data", lambda: _cleanup([owner_id, owner_b]))
        invalidate_usage_cache()

    return h.summary()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _require_quota_schema(h: Harness) -> bool:
    settings = get_settings()
    try:
        storage_repository.get_bucket_usage(settings.bucket)
        storage_repository.sum_active_reservations()
        return True
    except Exception as exc:  # noqa: BLE001
        print("\n" + "!" * 68)
        print("[Missing database migration] Storage quota functions/tables are unavailable:")
        print(f"  {exc}")
        print("Please run the following in Supabase -> SQL Editor:")
        print("  database/migrations/0004_storage_quota.sql")
        print("!" * 68)
        return False


def _make_ctx() -> tuple[OwnerContext, str]:
    from auth import device_auth, owner_manager

    owner, key = owner_manager.create_owner()
    bind = device_auth.bind_device(key, "Quota Test Device")
    return device_auth.verify_device(bind.device_token), owner["owner_id"]


def _md_payload(size_bytes: int) -> bytes:
    """Generate valid .md content of the given size (first line is text, ensuring it is not binary)."""
    head = b"# quota test\n"
    if size_bytes <= len(head):
        return head[:size_bytes]
    return head + b"a" * (size_bytes - len(head))


def _patch_total(total_bytes: int) -> None:
    """Temporarily shrink "total project capacity" to test the insufficient-space path."""
    settings = get_settings()
    object.__setattr__(settings, "storage_total_bytes", int(total_bytes))


def _active_reservations(owner_id: str) -> int:
    rows = storage_repository.list_reservations(owner_id, status="reserved", limit=200)
    return len(rows)


def _force_expire(reservation_id: str) -> None:
    """Push the reservation expires_at into the past (simulate timeout after a process crash)."""
    client = get_supabase_client()
    client.table("storage_reservations").update(
        {"expires_at": "2000-01-01T00:00:00+00:00"}
    ).eq("id", reservation_id).execute()


def _reservation_status(reservation_id: str) -> str:
    client = get_supabase_client()
    rows = (
        client.table("storage_reservations")
        .select("status")
        .eq("id", reservation_id)
        .execute()
        .data
    )
    return rows[0]["status"] if rows else "missing"


def _concurrent_reserve(
    ctx: OwnerContext,
    paths: list[str],
    size: int,
    total_bytes: int,
) -> list[Any]:
    """Use threads to concurrently grab the same quota, verifying no overselling."""
    import threading

    settings = get_settings()
    results: list[Any] = [None] * len(paths)
    barrier = threading.Barrier(len(paths))

    def worker(index: int) -> None:
        try:
            barrier.wait(timeout=30)
        except Exception:  # noqa: BLE001
            pass
        try:
            results[index] = storage_repository.reserve_slot(
                ctx.owner_id,
                settings.bucket,
                paths[index],
                size,
                total_bytes,
                ttl_seconds=120,
            )
        except Exception as exc:  # noqa: BLE001
            print(f"       [WARN] concurrent reservation exception: {exc}")
            results[index] = None

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(len(paths))]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    return results


def _purge_objects() -> None:
    storage = get_storage()
    for _owner, path in list(UPLOADED):
        try:
            storage.delete_file(path)
        except Exception as exc:  # noqa: BLE001
            print(f"       [WARN] failed to clean up object {path}: {exc}")
    UPLOADED.clear()
    invalidate_usage_cache()


def _cleanup(owner_ids: list[str]) -> None:
    from tests.harness import cleanup_owner

    client = get_supabase_client()
    for owner_id in owner_ids:
        try:
            client.table("storage_reservations").delete().eq("owner_id", owner_id).execute()
        except Exception as exc:  # noqa: BLE001
            print(f"       [WARN] failed to clean up reservations: {exc}")
        cleanup_owner(owner_id)


def _eq(actual, expected) -> None:
    assert actual == expected, f"Expected {expected!r}, got {actual!r}"


def _gt(actual, expected) -> None:
    assert actual > expected, f"Expected > {expected}, got {actual}"


def _truthy(value) -> None:
    assert value, f"Expected a truthy value, got {value!r}"


def _all_true(values) -> None:
    items = list(values)
    assert all(items), f"Contains False: {items}"


if __name__ == "__main__":
    sys.exit(main())
