"""兜底清理脚本：删除第一阶段遗留的 test-owner-* 测试数据。

运行：python -m tests.cleanup_test_data

安全边界：
  * 只处理 owner_id 以 `test-owner-` 开头的记录（第一阶段测试专用前缀）。
  * 第二阶段的测试用随机 UUID owner，由各测试脚本自己清理，不在此列。
  * 不会触碰任何真实 Owner 数据。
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
        print("没有发现需要清理的测试数据（前缀 test-owner-）。")
        return 0

    print(f"发现 {len(rows)} 个测试 owner，开始清理……")
    for row in rows:
        owner_id = row["owner_id"]
        removed_objects = _purge_storage(storage, owner_id)
        for table in DELETION_ORDER:
            client.table(table).delete().eq("owner_id", owner_id).execute()
        print(f"  {owner_id}: 删除 {removed_objects} 个 Storage 对象，数据库记录已清理")

    remaining = (
        client.table("owners")
        .select("owner_id")
        .like("owner_id", f"{TEST_PREFIX}%")
        .execute()
        .data
    )
    print(f"完成。剩余测试 owner：{len(remaining)} 个")
    return 0 if not remaining else 1


def _purge_storage(storage, owner_id: str) -> int:
    """按 {owner_id}/{session_id}/{filename} 逐层列出并删除对象。"""
    removed = 0
    try:
        for session_entry in storage.list_files(owner_id, limit=1000):
            session_dir = f"{owner_id}/{session_entry.get('name')}"
            objects = [
                f"{session_dir}/{item.get('name')}"
                for item in storage.list_files(session_dir, limit=1000)
            ]
            if objects:
                storage._bucket.remove(objects)  # noqa: SLF001 - 清理脚本需要批量删除
                removed += len(objects)
    except Exception as exc:  # noqa: BLE001
        print(f"  [WARN] 清理 {owner_id} 的 Storage 对象失败：{exc}")
    return removed


if __name__ == "__main__":
    sys.exit(main())
