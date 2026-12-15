"""Phase 1 · Storage acceptance tests.

Run:
    python -m tests.test_storage

Coverage: file type/size validation, upload of 5 formats, download, existence, metadata,
     signed URL, deletion, and consistency between uploaded_files metadata and Storage.
All test objects live under a random TEST_OWNER directory and are precisely deleted at the end.
"""

from __future__ import annotations

import sys
import uuid
from pathlib import Path
from typing import Any, Callable

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from config.settings import ConfigurationError, get_settings  # noqa: E402
from database import chat_repository as chat  # noqa: E402
from database import file_repository as files  # noqa: E402
from database import owner_repository as owners  # noqa: E402
from database.supabase_client import (  # noqa: E402
    NotFoundError,
    RepositoryError,
    ValidationError,
    get_supabase_client,
)
from storage.file_storage import FileStorage, get_storage  # noqa: E402

RESULTS: list[tuple[str, bool, str]] = []
TEST_OWNER = f"test-owner-{uuid.uuid4().hex[:12]}"

# Minimal usable fake file contents (only to verify the storage pipeline and magic-number checks)
SAMPLES: dict[str, bytes] = {
    "pdf": b"%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\ntrailer<</Root 1 0 R>>\n%%EOF\n",
    "docx": b"PK\x03\x04\x14\x00\x00\x00fake-docx-payload",
    "pptx": b"PK\x03\x04\x14\x00\x00\x00fake-pptx-payload",
    "txt": "Plain-text courseware content: Chapter 1 Operating Systems Overview".encode("utf-8"),
    "md": b"# Chapter 1\n\n- process\n- thread\n",
}
UPLOADED_PATHS: list[str] = []


# ---------------------------------------------------------------------------
# Test helpers
# ---------------------------------------------------------------------------
def ok(name: str) -> None:
    RESULTS.append((name, True, ""))
    print(f"  [PASS] {name}")


def fail(name: str, detail: str) -> None:
    RESULTS.append((name, False, detail))
    print(f"  [FAIL] {name}\n         {detail}")


def check(name: str, fn: Callable[[], Any]) -> Any:
    try:
        value = fn()
    except Exception as exc:  # noqa: BLE001
        fail(name, f"{type(exc).__name__}: {exc}")
        return None
    ok(name)
    return value


def expect_raises(name: str, fn: Callable[[], Any], exc_type: type[BaseException]) -> bool:
    try:
        fn()
    except exc_type as exc:
        ok(f"{name} (raised {type(exc).__name__})")
        return True
    except Exception as exc:  # noqa: BLE001
        fail(name, f"raised an unexpected exception {type(exc).__name__}: {exc}")
        return False
    fail(name, "expected an exception, but it returned normally")
    return False


def cleanup_db(owner_id: str) -> None:
    client = get_supabase_client()
    for table in ("review_records", "chat_messages", "uploaded_files", "chat_sessions", "owners"):
        try:
            client.table(table).delete().eq("owner_id", owner_id).execute()
        except Exception as exc:  # noqa: BLE001
            print(f"  [WARN] failed to clean up {table}: {exc}")


def cleanup_storage(storage: FileStorage) -> None:
    for path in list(UPLOADED_PATHS):
        try:
            storage.delete_file(path)
        except Exception as exc:  # noqa: BLE001
            print(f"  [WARN] failed to clean up object {path}: {exc}")


# ---------------------------------------------------------------------------
# Main flow
# ---------------------------------------------------------------------------
def main() -> int:
    print("=" * 68)
    print("Phase 1 · Storage acceptance tests")
    print(f"Test Owner: {TEST_OWNER}")
    print("=" * 68)

    # --- 0. Configuration ------------------------------------------------
    print("\n[1/9] Configuration and client")
    settings = get_settings()
    try:
        settings.assert_ready()
        ok("Configuration is complete")
    except ConfigurationError as exc:
        fail("Configuration is complete", str(exc))
        return _summary()

    if not settings.is_server_key:
        print("  [WARN] not using a service_role key; uploads will likely fail")

    try:
        storage = get_storage()
        ok(f"Storage client ready (bucket={storage.bucket})")
    except Exception as exc:  # noqa: BLE001
        fail("Storage client ready", str(exc))
        return _summary()

    print(f"       Bucket size limit: {storage.max_upload_bytes // (1024 * 1024)}MB")
    print(f"       Allowed types: {sorted(storage.allowed_extensions)}")

    # --- 1. Setup --------------------------------------------------------
    print("\n[2/9] Prepare test owner and session")
    if check("Create test owner", lambda: owners.ensure_owner(TEST_OWNER)) is None:
        return _summary()
    session = check(
        "Create test session",
        lambda: chat.create_session(TEST_OWNER, title="[TEST] Storage acceptance session"),
    )
    session_id = session["id"] if session else None

    # --- 2. Validation rules ---------------------------------------------
    print("\n[3/9] File validation (type / size / magic number)")
    tiny = FileStorage(max_upload_bytes=1024)
    expect_raises(
        "Rejects the unsupported extension .exe",
        lambda: tiny.validate_file("virus.exe", b"MZ\x90\x00"),
        ValidationError,
    )
    expect_raises(
        "Rejects a file over the size limit",
        lambda: tiny.validate_file("big.pdf", b"%PDF-1.4" + b"x" * 4096),
        ValidationError,
    )
    expect_raises(
        "Rejects a forged extension (.exe renamed to .pdf)",
        lambda: tiny.validate_file("fake.pdf", b"MZ\x90\x00not-a-pdf"),
        ValidationError,
    )
    expect_raises(
        "Rejects an empty file",
        lambda: tiny.validate_file("empty.txt", b""),
        ValidationError,
    )
    check(
        "Path sanitization: directory traversal is neutralized",
        lambda: _assert_safe_path(
            storage.build_storage_path(TEST_OWNER, session_id, "../../etc/passwd.pdf")
        ),
    )

    # --- 3. Upload five formats ------------------------------------------
    print("\n[4/9] Upload (PDF / DOCX / PPTX / TXT / MD)")
    first_upload: dict[str, Any] | None = None
    for ext, payload in SAMPLES.items():
        upload = check(
            f"upload_file() .{ext}",
            lambda e=ext, p=payload: storage.upload_file(
                owner_id=TEST_OWNER,
                session_id=session_id,
                filename=f"sample.{e}",
                data=p,
            ),
        )
        if upload is None:
            continue
        UPLOADED_PATHS.append(upload["storage_path"])
        if ext == "pdf":
            first_upload = upload

    if first_upload is None:
        cleanup_db(TEST_OWNER)
        cleanup_storage(storage)
        return _summary()

    path = first_upload["storage_path"]
    if path.startswith(f"{TEST_OWNER}/{session_id}/"):
        ok(f"Path convention is correct: {path}")
    else:
        fail("Path convention is correct", f"Actual {path}")

    # --- 4. Existence / metadata / download ------------------------------
    print("\n[5/9] Existence, object metadata, download")
    check(
        "file_exists() returns True for an uploaded file",
        lambda: _assert_true(storage.file_exists(path)),
    )
    check(
        "file_exists() returns False for a missing file",
        lambda: _assert_false(storage.file_exists(f"{TEST_OWNER}/_unassigned/nope.pdf")),
    )

    obj_meta = check(
        "get_file_metadata() returns object info",
        lambda: storage.get_file_metadata(path),
    )
    if obj_meta is not None:
        print(f"       Object metadata: { {k: obj_meta.get(k) for k in ('name', 'id')} }")

    downloaded = check("download_file() downloads successfully", lambda: storage.download_file(path))
    if downloaded is not None:
        if downloaded == SAMPLES["pdf"]:
            ok("Downloaded content matches the upload (byte-level)")
        else:
            fail("Downloaded content matches the upload", f"length {len(downloaded)} vs {len(SAMPLES['pdf'])}")

    signed = check(
        "create_signed_url() creates a short-lived signed URL",
        lambda: storage.create_signed_url(path, expires_in=60),
    )
    if signed:
        if signed.startswith("http") and "token=" in signed:
            ok("Signed URL format is correct (private bucket access)")
        else:
            fail("Signed URL format is correct", signed[:80])

    # --- 5. Database metadata --------------------------------------------
    print("\n[6/9] Database metadata (uploaded_files)")
    record = check(
        "create_file_record() writes metadata",
        lambda: files.create_file_record(
            TEST_OWNER,
            first_upload["original_filename"],
            first_upload["storage_path"],
            first_upload["file_type"],
            first_upload["file_size"],
            session_id=session_id,
        ),
    )
    if record is None:
        cleanup_storage(storage)
        cleanup_db(TEST_OWNER)
        return _summary()

    fetched = check(
        "get_file_metadata() reads metadata back",
        lambda: files.get_file_metadata(record["id"], TEST_OWNER),
    )
    if fetched is not None:
        if fetched["storage_path"] == path and fetched["file_size"] == len(SAMPLES["pdf"]):
            ok("Metadata matches the Storage object")
        else:
            fail("Metadata matches the Storage object", str(fetched))

    by_path = check(
        "get_file_by_storage_path() lookup succeeds",
        lambda: files.get_file_by_storage_path(path, TEST_OWNER),
    )
    if by_path is None:
        fail("get_file_by_storage_path() returns non-null", "returned None")

    # --- 6. Metadata update (extracted text) -----------------------------
    print("\n[7/9] Metadata update")
    updated = check(
        "update_file_metadata() writes extracted_text",
        lambda: files.save_extracted_text(TEST_OWNER, record["id"], "Chapter 1 Operating Systems Overview..."),
    )
    if updated is not None:
        if updated.get("extracted_text", "").startswith("Chapter 1"):
            ok("extracted_text updated")
        else:
            fail("extracted_text updated", str(updated.get("extracted_text")))

    check(
        "Unauthorized metadata updates are rejected",
        lambda: _assert_not_found(
            lambda: files.update_file_metadata(
                f"other-owner-{uuid.uuid4().hex[:8]}", record["id"], extracted_text="x"
            )
        ),
    )

    # --- 7. Delete -------------------------------------------------------
    print("\n[8/9] Delete (object + metadata)")
    removed = check("delete_file() deletes the object", lambda: storage.delete_file(path))
    if removed:
        check(
            "file_exists() is False after deletion",
            lambda: _assert_false(storage.file_exists(path)),
        )
        if path in UPLOADED_PATHS:
            UPLOADED_PATHS.remove(path)

    check(
        "delete_file_metadata() deletes metadata",
        lambda: _assert_true(files.delete_file_metadata(TEST_OWNER, record["id"])),
    )
    check(
        "Metadata is gone after deletion",
        lambda: _assert_none(files.get_file_metadata(record["id"], TEST_OWNER)),
    )
    check(
        "Deleting the object twice is idempotent",
        lambda: _assert_false(storage.delete_file(path)),
    )

    # --- 8. Cleanup ------------------------------------------------------
    print("\n[9/9] Cleanup")
    check("Clean up remaining test objects", lambda: _cleanup_storage_ok(storage))
    check("Clean up test database records", lambda: _cleanup_db_ok(TEST_OWNER))

    return _summary()


# ---------------------------------------------------------------------------
# Assertion helpers
# ---------------------------------------------------------------------------
def _assert_true(value: Any) -> None:
    assert value is True, f"Expected True, got {value!r}"


def _assert_false(value: Any) -> None:
    assert value is False, f"Expected False, got {value!r}"


def _assert_none(value: Any) -> None:
    assert value is None, f"Expected None, got {value!r}"


def _assert_safe_path(value: str) -> None:
    assert value.startswith(TEST_OWNER + "/"), value
    assert "../" not in value, value
    assert value.endswith("passwd.pdf"), value


def _assert_not_found(fn: Callable[[], Any]) -> None:
    try:
        fn()
    except NotFoundError:
        return
    raise AssertionError("Expected NotFoundError, but none was raised")


def _cleanup_storage_ok(storage: FileStorage) -> None:
    """Delete leftover objects and assert against the "real Storage state".

    The previous version asserted `UPLOADED_PATHS == []`, but cleanup_storage() only deletes objects
    and does not clear the list, so a successful cleanup was falsely reported as "still leftover".
    """
    tracked = list(UPLOADED_PATHS)          # record all processed paths first
    cleanup_storage(storage)
    UPLOADED_PATHS.clear()
    still_there = [p for p in tracked if storage.file_exists(p)]
    assert not still_there, f"Leftover objects remain in Storage: {still_there}"


def _cleanup_db_ok(owner_id: str) -> None:
    cleanup_db(owner_id)
    assert owners.get_owner(owner_id) is None


# ---------------------------------------------------------------------------
# Summary
# ---------------------------------------------------------------------------
def _summary() -> int:
    total = len(RESULTS)
    passed = sum(1 for _, ok_, _ in RESULTS if ok_)
    failed = total - passed

    print("\n" + "=" * 68)
    print(f"Result: {passed}/{total} passed, {failed} failed")
    if failed:
        print("\nFailures:")
        for name, ok_, detail in RESULTS:
            if not ok_:
                print(f"  - {name}: {detail}")
    print("=" * 68)
    return 0 if failed == 0 and total > 0 else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except RepositoryError as exc:
        print(f"\n[FATAL] Storage/database access failed: {exc}")
        sys.exit(2)
