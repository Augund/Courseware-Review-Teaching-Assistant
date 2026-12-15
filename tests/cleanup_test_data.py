"""Fallback cleanup script: delete leftover Phase 1 test-owner-* test data.

Run: python -m tests.cleanup_test_data

Safety boundaries:
  * Only handles records whose owner_id starts with `test-owner-` (the Phase 1 test-only prefix).
  * Phase 2 tests use random UUID owners and clean up after themselves; they are not included here.
  * Never touches any real Owner data.
"""

from __future__ import annotations

import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from database.supabase_client import get_supabase_client  # noqa: E402
from storage.file_storage import get_storage  # noqa: E402

TEST_PREFIX = "test-owner-"

DELETION_ORDER = (
    "devices",
    "review_records",
    "chat_messages",
    "uploaded_files",
    "chat_sessions",
    "owners",
)


def main() -> int:
    client = get_supabase_client()
    storage = get_storage()

    rows = (
        client.table("owners")
        .select("owner_id")
        .like("owner_id", f"{TEST_PREFIX}%")
        .execute()
        .data
    )
    if not rows:
        print("No test data found to clean up (prefix test-owner-).")
        return 0

    print(f"Found {len(rows)} test owners; starting cleanup...")
    for row in rows:
        owner_id = row["owner_id"]
        removed_objects = _purge_storage(storage, owner_id)
        for table in DELETION_ORDER:
            client.table(table).delete().eq("owner_id", owner_id).execute()
        print(f"  {owner_id}: deleted {removed_objects} Storage objects; database records cleaned up")

    remaining = (
        client.table("owners")
        .select("owner_id")
        .like("owner_id", f"{TEST_PREFIX}%")
        .execute()
        .data
    )
    print(f"Done. Remaining test owners: {len(remaining)}")
    return 0 if not remaining else 1


def _purge_storage(storage, owner_id: str) -> int:
    """List and delete objects level by level following {owner_id}/{session_id}/{filename}."""
    removed = 0
    try:
        for session_entry in storage.list_files(owner_id, limit=1000):
            session_dir = f"{owner_id}/{session_entry.get('name')}"
            objects = [
                f"{session_dir}/{item.get('name')}"
                for item in storage.list_files(session_dir, limit=1000)
            ]
            if objects:
                storage._bucket.remove(objects)  # noqa: SLF001 - the cleanup script needs batch delete
                removed += len(objects)
    except Exception as exc:  # noqa: BLE001
        print(f"  [WARN] failed to clean Storage objects for {owner_id}: {exc}")
    return removed


if __name__ == "__main__":
    sys.exit(main())
