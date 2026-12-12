"""第二阶段测试公共工具（供 test_owner / test_device_* / test_data_isolation 复用）。"""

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
    """极简测试运行器：打印 [PASS]/[FAIL]/[SKIP] 并汇总。"""

    def __init__(self, title: str) -> None:
        self.title = title
        self.results: list[tuple[str, str, str]] = []  # (name, status, detail)
        print("=" * 68)
        print(title)
        print("=" * 68)

    # -- 输出 ------------------------------------------------------------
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

    # -- 断言 ------------------------------------------------------------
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
            self._record(name, "PASS", f"抛出 {type(exc).__name__}")
            return True
        except Exception as exc:  # noqa: BLE001
            self._record(name, "FAIL", f"非预期异常 {type(exc).__name__}: {exc}")
            return False
        self._record(name, "FAIL", f"预期 {exc_type.__name__}，但正常返回")
        return False

    def assert_that(self, name: str, fn: Callable[[], Any]) -> bool:
        """fn 内部用 assert 表达预期。"""
        try:
            fn()
        except AssertionError as exc:
            self._record(name, "FAIL", str(exc) or "断言失败")
            return False
        except Exception as exc:  # noqa: BLE001
            self._record(name, "FAIL", f"{type(exc).__name__}: {exc}")
            return False
        self._record(name, "PASS")
        return True

    def skip(self, name: str, reason: str) -> None:
        self._record(name, "SKIP", reason)

    # -- 汇总 ------------------------------------------------------------
    def summary(self) -> int:
        total = len(self.results)
        passed = sum(1 for _, status, _ in self.results if status == "PASS")
        failed = sum(1 for _, status, _ in self.results if status == "FAIL")
        skipped = sum(1 for _, status, _ in self.results if status == "SKIP")

        print("\n" + "=" * 68)
        line = f"结果：{passed}/{total} 通过"
        if skipped:
            line += f"，{skipped} 跳过"
        line += f"，{failed} 失败"
        print(line)
        if failed:
            print("\n失败项：")
            for name, status, detail in self.results:
                if status == "FAIL":
                    print(f"  - {name}: {detail}")
        print("=" * 68)
        return 0 if failed == 0 and total > 0 else 1


def cleanup_owner(owner_id: str) -> None:
    """只删除指定 owner 的数据，不触碰真实记录。"""
    client = get_supabase_client()
    for table in TABLES_IN_DELETE_ORDER:
        try:
            client.table(table).delete().eq("owner_id", owner_id).execute()
        except Exception as exc:  # noqa: BLE001
            print(f"  [WARN] 清理 {table} 失败：{exc}")


def cleanup_owner_set(owner_ids: list[str]) -> None:
    for owner_id in owner_ids:
        cleanup_owner(owner_id)


#: 第二阶段迁移新增的字段（表, 列）
STAGE2_COLUMNS = (
    ("owners", "owner_key_hash"),
    ("owners", "owner_key_created_at"),
    ("devices", "user_agent"),
)

#: 第三阶段迁移新增的字段/表
STAGE3_COLUMNS = (
    ("review_records", "exam_settings"),
    ("review_records", "public_exam_data"),
    ("review_records", "internal_exam_data"),
    ("review_records", "current_stage"),
    ("review_records", "flow_state"),
    ("flow_states", "flow_uuid"),
)


def require_stage2_schema() -> bool:
    """前置检查：确认 0002_device_auth.sql 已执行。

    缺字段时给出可操作的提示，而不是让测试在深处抛 42703。
    """
    client = get_supabase_client()
    missing: list[str] = []
    for table, column in STAGE2_COLUMNS:
        try:
            client.table(table).select(column).limit(1).execute()
        except Exception:  # noqa: BLE001 - 缺列一定是异常
            missing.append(f"{table}.{column}")

    if missing:
        print("\n" + "!" * 68)
        print("[缺少数据库迁移] 以下字段不存在：" + "、".join(missing))
        print("请到 Supabase → SQL Editor 执行：")
        print("  database/migrations/0002_device_auth.sql")
        print("执行完成后重新运行本测试。")
        print("!" * 68)
        return False
    return True


def require_stage3_schema() -> bool:
    """前置检查：确认 0003_review_flow.sql 已执行。"""
    client = get_supabase_client()
    missing: list[str] = []
    for table, column in STAGE3_COLUMNS:
        try:
            client.table(table).select(column).limit(1).execute()
        except Exception:  # noqa: BLE001
            missing.append(f"{table}.{column}")

    if missing:
        print("\n" + "!" * 68)
        print("[缺少数据库迁移] 以下字段/表不存在：" + "、".join(missing))
        print("请到 Supabase → SQL Editor 执行：")
        print("  database/migrations/0003_review_flow.sql")
        print("执行完成后重新运行本测试。")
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
