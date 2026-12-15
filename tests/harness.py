"""Phase 2 shared test utilities (reused by test_owner / test_device_* / test_data_isolation)."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Callable

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from database.supabase_client import get_supabase_client

TABLES_IN_DELETE_ORDER = (
    "devices",
    "review_records",
    "chat_messages",
    "uploaded_files",
    "chat_sessions",
    "owners",
)


class Harness:
    """Minimal test runner: prints [PASS]/[FAIL]/[SKIP] and a summary."""

    def __init__(self, title: str) -> None:
        self.title = title
        self.results: list[tuple[str, str, str]] = []  # (name, status, detail)
        print("=" * 68)
        print(title)
        print("=" * 68)

    # -- output ----------------------------------------------------------
    def section(self, text: str) -> None:
        print(f"\n{text}")

    def _record(self, name: str, status: str, detail: str = "") -> None:
        self.results.append((name, status, detail))
        if status == "PASS":
            print(f"  [PASS] {name}")
        elif status == "SKIP":
            print(f"  [SKIP] {name} —— {detail}")
        else:
            print(f"  [FAIL] {name}\n         {detail}")

    # -- assertions ------------------------------------------------------
    def check(self, name: str, fn: Callable[[], Any]) -> Any:
        try:
            value = fn()
        except Exception as exc:  # noqa: BLE001
            self._record(name, "FAIL", f"{type(exc).__name__}: {exc}")
            return None
        self._record(name, "PASS")
        return value

    def expect(self, name: str, fn: Callable[[], Any], exc_type: type[BaseException]) -> bool:
        try:
            fn()
        except exc_type as exc:
            self._record(name, "PASS", f"raised {type(exc).__name__}")
            return True
        except Exception as exc:  # noqa: BLE001
            self._record(name, "FAIL", f"unexpected exception {type(exc).__name__}: {exc}")
            return False
        self._record(name, "FAIL", f"expected {exc_type.__name__}, but returned normally")
        return False

    def assert_that(self, name: str, fn: Callable[[], Any]) -> bool:
        """fn expresses expectations using assert internally."""
        try:
            fn()
        except AssertionError as exc:
            self._record(name, "FAIL", str(exc) or "assertion failed")
            return False
        except Exception as exc:  # noqa: BLE001
            self._record(name, "FAIL", f"{type(exc).__name__}: {exc}")
            return False
        self._record(name, "PASS")
        return True

    def skip(self, name: str, reason: str) -> None:
        self._record(name, "SKIP", reason)

    # -- summary ---------------------------------------------------------
    def summary(self) -> int:
        total = len(self.results)
        passed = sum(1 for _, status, _ in self.results if status == "PASS")
        failed = sum(1 for _, status, _ in self.results if status == "FAIL")
        skipped = sum(1 for _, status, _ in self.results if status == "SKIP")

        print("\n" + "=" * 68)
        line = f"Result: {passed}/{total} passed"
        if skipped:
            line += f", {skipped} skipped"
        line += f", {failed} failed"
        print(line)
        if failed:
            print("\nFailures:")
            for name, status, detail in self.results:
                if status == "FAIL":
                    print(f"  - {name}: {detail}")
        print("=" * 68)
        return 0 if failed == 0 and total > 0 else 1


def cleanup_owner(owner_id: str) -> None:
    """Delete only the given owner's data, never touching real records."""
    client = get_supabase_client()
    for table in TABLES_IN_DELETE_ORDER:
        try:
            client.table(table).delete().eq("owner_id", owner_id).execute()
        except Exception as exc:  # noqa: BLE001
            print(f"  [WARN] failed to clean up {table}: {exc}")


def cleanup_owner_set(owner_ids: list[str]) -> None:
    for owner_id in owner_ids:
        cleanup_owner(owner_id)


#: Columns added by the Phase 2 migration (table, column)
STAGE2_COLUMNS = (
    ("owners", "owner_key_hash"),
    ("owners", "owner_key_created_at"),
    ("devices", "user_agent"),
)

#: Columns/tables added by the Phase 3 migration
STAGE3_COLUMNS = (
    ("review_records", "exam_settings"),
    ("review_records", "public_exam_data"),
    ("review_records", "internal_exam_data"),
    ("review_records", "current_stage"),
    ("review_records", "flow_state"),
    ("flow_states", "flow_uuid"),
)


def require_stage2_schema() -> bool:
    """Pre-check: confirm 0002_device_auth.sql has been run.

    When a column is missing, give an actionable hint instead of letting the test fail deep inside with 42703.
    """
    client = get_supabase_client()
    missing: list[str] = []
    for table, column in STAGE2_COLUMNS:
        try:
            client.table(table).select(column).limit(1).execute()
        except Exception:  # noqa: BLE001 - a missing column always raises
            missing.append(f"{table}.{column}")

    if missing:
        print("\n" + "!" * 68)
        print("[Missing database migration] These columns do not exist: " + ", ".join(missing))
        print("Please run the following in Supabase → SQL Editor:")
        print("  database/migrations/0002_device_auth.sql")
        print("Then re-run this test.")
        print("!" * 68)
        return False
    return True


def require_stage3_schema() -> bool:
    """Pre-check: confirm 0003_review_flow.sql has been run."""
    client = get_supabase_client()
    missing: list[str] = []
    for table, column in STAGE3_COLUMNS:
        try:
            client.table(table).select(column).limit(1).execute()
        except Exception:  # noqa: BLE001
            missing.append(f"{table}.{column}")

    if missing:
        print("\n" + "!" * 68)
        print("[Missing database migration] These columns/tables do not exist: " + ", ".join(missing))
        print("Please run the following in Supabase → SQL Editor:")
        print("  database/migrations/0003_review_flow.sql")
        print("Then re-run this test.")
        print("!" * 68)
        return False
    return True


__all__ = [
    "Harness",
    "STAGE2_COLUMNS",
    "STAGE3_COLUMNS",
    "cleanup_owner",
    "cleanup_owner_set",
    "require_stage2_schema",
    "require_stage3_schema",
    "TABLES_IN_DELETE_ORDER",
]
