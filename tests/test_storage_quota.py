"""第四阶段 · 单 Bucket 项目容量（真实 Supabase）。

运行：python -m tests.test_storage_quota

前置：先在 Supabase SQL Editor 执行 database/migrations/0004_storage_quota.sql
      未执行时本测试会明确提示并以退出码 2 结束（不判失败）。

覆盖：
  [1] 空间统计：SQL 函数 / 递归列举 / 配置三处一致
  [2] 单文件 20~48 MB 上传成功并正确记账
  [3] 单文件超过 50 MB 被拒绝（无对象、无记录）
  [4] 项目剩余空间不足被拒绝（无对象、无记录、预留已释放）
  [5] 恰好占满边界允许
  [6] 删除后空间立即下降
  [7] Storage 删除失败时保留元数据
  [8] 并发预留不会超卖
  [9] 跨 Owner 隔离
 [10] 上传中途崩溃：预留过期后自动回收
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

SESSION_TITLE = "[TEST] 容量管理"
UPLOADED: list[tuple[str, str]] = []  # (owner_id, storage_path)


# ---------------------------------------------------------------------------
def main() -> int:
    h = Harness("第四阶段 · 单 Bucket 项目容量")

    if not _require_quota_schema(h):
        return 2

    settings = get_settings()
    print(
        f"       桶={settings.bucket} 总容量={settings.storage_total_mb:g}MB "
        f"单文件上限={settings.max_upload_mb:g}MB"
    )

    ctx, owner_id = h.check("创建 Owner A + 设备", _make_ctx) or (None, None)
    if ctx is None:
        return h.summary()
    ctx_b, owner_b = h.check("创建 Owner B + 设备", _make_ctx) or (None, None)
    if ctx_b is None:
        _cleanup([owner_id])
        return h.summary()

    try:
        session = h.check(
            "创建 Owner A 的会话",
            lambda: __import__("database.chat_repository", fromlist=["x"]).create_session(
                owner_id, title=SESSION_TITLE
            ),
        )
        if session is None:
            return h.summary()
        session_id = session["id"]

        # ==================================================================
        h.section("[1] 空间统计一致性")
        invalidate_usage_cache()
        bucket_usage = h.check(
            "storage_usage_total() 可用",
            lambda: storage_repository.get_bucket_usage(settings.bucket),
        )
        recursive = h.check(
            "递归列举统计可用",
            lambda: get_storage().usage_recursive(),
        )
        if bucket_usage is not None and recursive is not None:
            h.assert_that(
                "SQL 统计与递归列举字节数一致",
                lambda: _eq(bucket_usage["total_bytes"], recursive["total_bytes"]),
            )
            h.assert_that(
                "SQL 统计与递归列举对象数一致",
                lambda: _eq(bucket_usage["object_count"], recursive["object_count"]),
            )
            print(
                f"       实测：{bucket_usage['object_count']} 个对象 / "
                f"{format_bytes(bucket_usage['total_bytes'])}"
            )

        usage = h.check("current_usage() 返回快照", lambda: storage_quota_service.current_usage())
        if usage is not None:
            h.assert_that(
                "总容量为 1 GB",
                lambda: _eq(usage.total_bytes, 1024 * MB),
            )
            h.assert_that(
                "已用 = Storage 真实字节",
                lambda: _eq(usage.used_bytes, bucket_usage["total_bytes"] if bucket_usage else -1),
            )

        summary = h.check("storage_summary() 可渲染", lambda: file_service.storage_summary(ctx))
        if summary is not None:
            h.assert_that(
                "摘要含全部展示字段",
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
                "单文件上限显示为 50 MB",
                lambda: _eq(summary["max_upload_label"], "50 MB"),
            )

        before = storage_quota_service.current_usage().used_bytes

        # ==================================================================
        h.section("[2] 正常上传并记账")
        payload = _md_payload(20 * MB)
        record = h.check(
            "上传 20 MB 课件",
            lambda: file_service.upload_courseware(ctx, session_id, "big-20mb.md", payload),
        )
        if record is not None:
            UPLOADED.append((owner_id, record["storage_path"]))
            h.assert_that(
                "元数据 file_size 等于真实大小",
                lambda: _eq(record["file_size"], len(payload)),
            )
            h.assert_that(
                "Storage 中对象大小一致",
                lambda: _eq(get_storage().get_object_size(record["storage_path"]), len(payload)),
            )
            invalidate_usage_cache()
            after = storage_quota_service.current_usage()
            h.assert_that(
                "已用空间增加 = 文件大小",
                lambda: _eq(after.used_bytes - before, len(payload)),
            )
            h.assert_that(
                "课件数量 +1",
                lambda: _gt(file_service.count_courseware(ctx), 0),
            )

        # ==================================================================
        h.section("[3] 单文件超过 50 MB 被拒绝")
        too_big = _md_payload(51 * MB)
        h.expect(
            "51 MB 上传被拒绝",
            lambda: file_service.upload_courseware(ctx, session_id, "too-big.md", too_big),
            Exception,
        )
        h.assert_that(
            "被拒绝的文件没有写入 Storage",
            lambda: _eq(get_storage().get_object_size(f"{owner_id}/{session_id}/too-big.md"), None),
        )
        h.assert_that(
            "被拒绝的文件没有数据库记录",
            lambda: _eq(
                file_repository.get_file_by_storage_path(
                    f"{owner_id}/{session_id}/too-big.md", owner_id
                ),
                None,
            ),
        )

        # ==================================================================
        h.section("[4] 项目剩余空间不足被拒绝")
        current = storage_quota_service.current_usage()
        # 只给「已用 + 1 字节」的额度：任何非空文件都放不下
        tiny_total = current.used_bytes + 1
        old_total = settings.storage_total_bytes
        _patch_total(tiny_total)
        try:
            invalidate_usage_cache()
            h.expect(
                "剩余 1 字节时上传 1 MB 被拒绝",
                lambda: file_service.upload_courseware(
                    ctx, session_id, "reject.md", _md_payload(1 * MB)
                ),
                StorageQuotaExceededError,
            )
            h.assert_that(
                "拒绝时没有对象",
                lambda: _eq(
                    get_storage().get_object_size(f"{owner_id}/{session_id}/reject.md"), None
                ),
            )
            h.assert_that(
                "拒绝时没有记录",
                lambda: _eq(
                    file_repository.get_file_by_storage_path(
                        f"{owner_id}/{session_id}/reject.md", owner_id
                    ),
                    None,
                ),
            )
            h.assert_that(
                "拒绝后没有残留的预留",
                lambda: _eq(_active_reservations(owner_id), 0),
            )
        finally:
            _patch_total(old_total)
            invalidate_usage_cache()

        # ==================================================================
        h.section("[5] 恰好占满边界")
        current = storage_quota_service.current_usage()
        edge_payload = _md_payload(2 * MB)
        edge_total = current.used_bytes + len(edge_payload)  # 精确到字节
        _patch_total(edge_total)
        try:
            invalidate_usage_cache()
            edge_record = h.check(
                "剩余空间恰好等于文件大小时允许上传",
                lambda: file_service.upload_courseware(
                    ctx, session_id, "edge.md", edge_payload
                ),
            )
            if edge_record is not None:
                UPLOADED.append((owner_id, edge_record["storage_path"]))
                invalidate_usage_cache()
                h.assert_that(
                    "上传后已用 = 总容量",
                    lambda: _eq(
                        storage_quota_service.current_usage().used_bytes,
                        edge_total,
                    ),
                )
                h.assert_that(
                    "剩余空间为 0",
                    lambda: _eq(storage_quota_service.current_usage().available_bytes, 0),
                )
                h.expect(
                    "再传 1 字节也被拒绝",
                    lambda: file_service.upload_courseware(
                        ctx, session_id, "one-byte.md", b"x"
                    ),
                    StorageQuotaExceededError,
                )
        finally:
            _patch_total(old_total)
            invalidate_usage_cache()

        # ==================================================================
        h.section("[6] 删除课件后空间立即下降")
        if record is not None:
            before_delete = storage_quota_service.current_usage().used_bytes
            size = record["file_size"]
            h.check("删除 20 MB 课件", lambda: file_service.delete_courseware(ctx, record["id"]))
            h.assert_that(
                "对象已被删除",
                lambda: _eq(get_storage().get_object_size(record["storage_path"]), None),
            )
            h.assert_that(
                "数据库记录已删除",
                lambda: _eq(file_repository.get_file_metadata(record["id"], owner_id), None),
            )
            after_delete = storage_quota_service.current_usage(use_cache=False).used_bytes
            h.assert_that(
                "已用空间下降 = 文件大小",
                lambda: _eq(before_delete - after_delete, size),
            )
            if (owner_id, record["storage_path"]) in UPLOADED:
                UPLOADED.remove((owner_id, record["storage_path"]))

        # ==================================================================
        h.section("[7] Storage 删除失败时保留元数据")
        keep = h.check(
            "上传一份用于测试删除失败的课件",
            lambda: file_service.upload_courseware(
                ctx, session_id, "keep-me.md", _md_payload(1 * MB)
            ),
        )
        if keep is not None:
            UPLOADED.append((owner_id, keep["storage_path"]))

            class _StubbornStorage:
                """包装真实 Storage，让 delete_file 声称失败且对象仍然存在。"""

                def __init__(self, inner):
                    self._inner = inner

                def __getattr__(self, name):
                    return getattr(self._inner, name)

                def delete_file(self, path):
                    return False  # 模拟删除没有生效

                def file_exists(self, path):
                    return True  # 对象仍在

            original_get_storage = file_service.get_storage
            file_service.get_storage = lambda: _StubbornStorage(original_get_storage())
            try:
                h.expect(
                    "Storage 删除失败时抛 StorageError",
                    lambda: file_service.delete_courseware(ctx, keep["id"]),
                    StorageError,
                )
            finally:
                file_service.get_storage = original_get_storage
            h.assert_that(
                "失败时元数据仍在",
                lambda: _truthy(file_repository.get_file_metadata(keep["id"], owner_id)),
            )
            h.assert_that(
                "失败时对象仍在",
                lambda: _truthy(get_storage().get_object_size(keep["storage_path"])),
            )
            h.check("恢复后删除成功", lambda: file_service.delete_courseware(ctx, keep["id"]))
            if (owner_id, keep["storage_path"]) in UPLOADED:
                UPLOADED.remove((owner_id, keep["storage_path"]))

        # ==================================================================
        h.section("[8] 并发预留不会超卖")
        invalidate_usage_cache()
        current = storage_quota_service.current_usage(use_cache=False)
        old_total = settings.storage_total_bytes
        # 只留 3 MB 额度，然后并发抢 10 个 1 MB 预留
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
                "并发抢 3 MB 额度只成功 3 个",
                lambda: _eq(len(granted), 3),
            )
        finally:
            for res in granted:
                storage_repository.release_reservation(res["id"])
            _patch_total(old_total)
            invalidate_usage_cache()

        # ==================================================================
        h.section("[9] 跨 Owner 隔离")
        a_only = h.check(
            "Owner A 再传一份课件",
            lambda: file_service.upload_courseware(ctx, session_id, "a-only.md", _md_payload(1 * MB)),
        )
        if a_only is not None:
            UPLOADED.append((owner_id, a_only["storage_path"]))
            h.expect(
                "Owner B 无法删除 Owner A 的课件",
                lambda: file_service.delete_courseware(ctx_b, a_only["id"]),
                Exception,
            )
            h.assert_that(
                "越权删除后对象仍在",
                lambda: _eq(get_storage().get_object_size(a_only["storage_path"]), a_only["file_size"]),
            )
        h.assert_that(
            "Owner B 看不到 Owner A 的课件",
            lambda: _eq(file_repository.list_files(owner_b), []),
        )

        # ==================================================================
        h.section("[10] 预留过期自动回收")
        invalidate_usage_cache()
        current = storage_quota_service.current_usage(use_cache=False)
        one_mb = 1 * MB
        # 预算 = 已用 + 1 MB：只够放一个 1 MB 文件。
        # 若过期预留仍被计入，下面的第二次预留就会失败。
        budget_total = current.used_bytes + one_mb

        expired = storage_repository.reserve_slot(
            owner_id,
            settings.bucket,
            f"{owner_id}/{session_id}/expired.md",
            one_mb,
            budget_total,
            ttl_seconds=60,
        )
        h.assert_that("过期前可以预留", lambda: _truthy(expired))
        if expired is not None:
            # 仍有效时再抢同一份额度 → 必须被拒绝
            blocked = storage_repository.reserve_slot(
                owner_id,
                settings.bucket,
                f"{owner_id}/{session_id}/blocked.md",
                one_mb,
                budget_total,
                ttl_seconds=60,
            )
            h.assert_that(
                "预留有效期内第二份申请被拒绝（额度真的被占用）",
                lambda: _eq(blocked is None, True),
            )
            h.assert_that(
                "有效预留计入 storage_reserved_total",
                lambda: _eq(storage_repository.sum_active_reservations(), one_mb),
            )

            # 强制过期后应自动回收
            _force_expire(expired["id"])
            h.assert_that(
                "过期后 storage_reserved_total 归零",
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
                "过期预留被回收后额度可用",
                lambda: _eq(squeezed is not None, True),
            )
            if squeezed is not None:
                storage_repository.release_reservation(squeezed["id"])

            h.assert_that(
                "过期预留状态变为 released",
                lambda: _eq(_reservation_status(expired["id"]), "released"),
            )

    finally:
        h.section("[清理]")
        h.check("删除测试对象", lambda: _purge_objects())
        h.check("清理测试数据", lambda: _cleanup([owner_id, owner_b]))
        invalidate_usage_cache()

    return h.summary()


# ---------------------------------------------------------------------------
# 辅助
# ---------------------------------------------------------------------------
def _require_quota_schema(h: Harness) -> bool:
    settings = get_settings()
    try:
        storage_repository.get_bucket_usage(settings.bucket)
        storage_repository.sum_active_reservations()
        return True
    except Exception as exc:  # noqa: BLE001
        print("\n" + "!" * 68)
        print("[缺少数据库迁移] 存储配额函数/表不可用：")
        print(f"  {exc}")
        print("请到 Supabase → SQL Editor 执行：")
        print("  database/migrations/0004_storage_quota.sql")
        print("!" * 68)
        return False


def _make_ctx() -> tuple[OwnerContext, str]:
    from auth import device_auth, owner_manager

    owner, key = owner_manager.create_owner()
    bind = device_auth.bind_device(key, "Quota Test Device")
    return device_auth.verify_device(bind.device_token), owner["owner_id"]


def _md_payload(size_bytes: int) -> bytes:
    """生成指定大小的合法 .md 内容（首行是文本，保证不是二进制）。"""
    head = b"# quota test\n"
    if size_bytes <= len(head):
        return head[:size_bytes]
    return head + b"a" * (size_bytes - len(head))


def _patch_total(total_bytes: int) -> None:
    """临时把「项目总容量」改小，用来测试剩余空间不足的路径。"""
    settings = get_settings()
    object.__setattr__(settings, "storage_total_bytes", int(total_bytes))


def _active_reservations(owner_id: str) -> int:
    rows = storage_repository.list_reservations(owner_id, status="reserved", limit=200)
    return len(rows)


def _force_expire(reservation_id: str) -> None:
    """把预留的 expires_at 推到过去（模拟进程崩溃后超时）。"""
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
    """用线程并发抢同一份额度，验证不会超卖。"""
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
            print(f"       [WARN] 并发预留异常：{exc}")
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
            print(f"       [WARN] 清理对象 {path} 失败：{exc}")
    UPLOADED.clear()
    invalidate_usage_cache()


def _cleanup(owner_ids: list[str]) -> None:
    from tests.harness import cleanup_owner

    client = get_supabase_client()
    for owner_id in owner_ids:
        try:
            client.table("storage_reservations").delete().eq("owner_id", owner_id).execute()
        except Exception as exc:  # noqa: BLE001
            print(f"       [WARN] 清理预留失败：{exc}")
        cleanup_owner(owner_id)


def _eq(actual, expected) -> None:
    assert actual == expected, f"期望 {expected!r}，实际 {actual!r}"


def _gt(actual, expected) -> None:
    assert actual > expected, f"期望 > {expected}，实际 {actual}"


def _truthy(value) -> None:
    assert value, f"期望非空，实际 {value!r}"


def _all_true(values) -> None:
    items = list(values)
    assert all(items), f"存在 False：{items}"


if __name__ == "__main__":
    sys.exit(main())
