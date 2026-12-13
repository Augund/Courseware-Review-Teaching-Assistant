"""storage_reservations 表的访问 + 存储配额 RPC。

职责边界：
  * 本模块是唯一调用 `storage_reservations` 表与配额 RPC 的地方；
  * 业务判断（能不能传、提示什么）在 services/storage_quota_service.py；
  * 真实已用空间来自 `public.storage_usage_total()`，
    它由 database/migrations/0004_storage_quota.sql 定义的 SECURITY DEFINER
    函数在 storage.objects 上统计，**不是**本地记录推算。

并发保证：
  * `reserve_storage_slot()` 在 PostgreSQL 事务级 advisory lock 下完成
    「回收过期预留 → 读取真实已用 → 累加未落地预留 → 判断 → 写入预留」，
    因此两个设备同时上传也不会同时占用同一份剩余容量。
"""

from __future__ import annotations

import logging
from typing import Any

from database.supabase_client import (
    RepositoryError,
    ValidationError,
    delete_rows,
    fetch_rows,
    get_supabase_client,
    require_text,
    require_uuid,
)

logger = logging.getLogger(__name__)

RESERVATION_TABLE = "storage_reservations"

RESERVATION_STATUSES = {"reserved", "committed", "released"}

#: 迁移未执行时 PostgREST 返回的错误特征
_MISSING_SCHEMA_MARKERS = (
    "does not exist",
    "could not find the function",
    "schema cache",
    "pgrst202",
    "pgrst205",
)


def is_missing_quota_schema(exc: Exception) -> bool:
    """判断异常是否来自“0004 迁移还没执行”。"""
    message = str(exc).lower()
    return any(marker in message for marker in _MISSING_SCHEMA_MARKERS)


class QuotaSchemaMissingError(RepositoryError):
    """0004_storage_quota.sql 尚未执行。"""


# ---------------------------------------------------------------------------
# 真实用量
# ---------------------------------------------------------------------------
def _call_rpc(function: str, params: dict[str, Any], context: str) -> Any:
    client = get_supabase_client()
    try:
        response = client.rpc(function, params).execute()
    except Exception as exc:  # noqa: BLE001
        if is_missing_quota_schema(exc):
            raise QuotaSchemaMissingError(
                f"{context} 失败：{function}() 不存在。"
                "请先在 Supabase SQL Editor 执行 database/migrations/0004_storage_quota.sql"
            ) from exc
        raise RepositoryError(f"{context} 失败：{exc}") from exc
    return getattr(response, "data", None)


def _normalize_usage(data: Any) -> dict[str, int]:
    """RPC 返回 0/1 行，统一成 {object_count, total_bytes}。"""
    row: dict[str, Any] = {}
    if isinstance(data, list):
        row = data[0] if data else {}
    elif isinstance(data, dict):
        row = data
    elif data is not None:
        row = getattr(data, "data", None) or {}

    def _int(key: str) -> int:
        try:
            return max(0, int(row.get(key) or 0))
        except (TypeError, ValueError):
            return 0

    return {"object_count": _int("object_count"), "total_bytes": _int("total_bytes")}


def get_bucket_usage(bucket: str) -> dict[str, int]:
    """整个桶的真实用量（对象数 + 字节数）。"""
    bucket = require_text(bucket, "bucket", max_len=128)
    data = _call_rpc(
        "storage_usage_total",
        {"p_bucket": bucket},
        f"统计桶 {bucket} 的用量",
    )
    return _normalize_usage(data)


def get_prefix_usage(bucket: str, prefix: str) -> dict[str, int]:
    """某个前缀（如 `{owner_id}/`）下的真实用量。"""
    bucket = require_text(bucket, "bucket", max_len=128)
    data = _call_rpc(
        "storage_usage_by_prefix",
        {"p_bucket": bucket, "p_prefix": prefix or ""},
        f"统计桶 {bucket} 前缀 {prefix} 的用量",
    )
    return _normalize_usage(data)


# ---------------------------------------------------------------------------
# 容量预留
# ---------------------------------------------------------------------------
def reserve_slot(
    owner_id: str,
    bucket: str,
    storage_path: str,
    file_size: int,
    total_bytes: int,
    *,
    ttl_seconds: int = 900,
) -> dict[str, Any] | None:
    """原子地预留一份容量。

    返回预留行 `{id, expires_at, ...}`；容量不足时返回 **None**（不是异常）。
    """
    owner_id = require_text(owner_id, "owner_id", max_len=128)
    bucket = require_text(bucket, "bucket", max_len=128)
    storage_path = require_text(storage_path, "storage_path", max_len=1024)
    if int(file_size) <= 0:
        raise ValidationError("file_size 必须大于 0")
    if int(total_bytes) <= 0:
        raise ValidationError("total_bytes 必须大于 0")

    data = _call_rpc(
        "reserve_storage_slot",
        {
            "p_owner_id": owner_id,
            "p_bucket": bucket,
            "p_storage_path": storage_path,
            "p_file_size": int(file_size),
            "p_total_bytes": int(total_bytes),
            "p_ttl_seconds": max(60, min(int(ttl_seconds), 3600)),
        },
        "预留存储容量",
    )
    row = _first_row(data)
    if not row or not row.get("reservation_id"):
        logger.info(
            "容量预留被拒绝：owner=%s size=%d total=%d", owner_id, int(file_size), int(total_bytes)
        )
        return None

    reservation_id = str(row["reservation_id"])
    fetched = get_reservation(reservation_id, owner_id)
    return fetched or {"id": reservation_id, "expires_at": row.get("expires_at")}


def _first_row(data: Any) -> dict[str, Any]:
    if isinstance(data, list):
        return data[0] if data else {}
    if isinstance(data, dict):
        return data
    return {}


def commit_reservation(reservation_id: str, file_id: str | None = None) -> bool:
    """标记预留已成功落地（幂等：已不是 reserved 时返回 False）。"""
    reservation_id = require_uuid(reservation_id, "reservation_id")
    params: dict[str, Any] = {"p_reservation_id": reservation_id}
    if file_id:
        params["p_file_id"] = require_uuid(file_id, "file_id")
    data = _call_rpc("commit_storage_reservation", params, "提交容量预留")
    return bool(data)


def release_reservation(reservation_id: str) -> bool:
    """释放预留（幂等）。"""
    reservation_id = require_uuid(reservation_id, "reservation_id")
    data = _call_rpc(
        "release_storage_reservation",
        {"p_reservation_id": reservation_id},
        "释放容量预留",
    )
    return bool(data)


def get_reservation(reservation_id: str, owner_id: str) -> dict[str, Any] | None:
    reservation_id = require_uuid(reservation_id, "reservation_id")
    owner_id = require_text(owner_id, "owner_id", max_len=128)
    rows = fetch_rows(
        RESERVATION_TABLE,
        {"id": reservation_id, "owner_id": owner_id},
        "查询容量预留",
        limit=1,
    )
    return rows[0] if rows else None


def list_reservations(
    owner_id: str,
    *,
    status: str | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    owner_id = require_text(owner_id, "owner_id", max_len=128)
    match: dict[str, Any] = {"owner_id": owner_id}
    if status is not None:
        if status not in RESERVATION_STATUSES:
            raise ValidationError(f"status 不合法：{status!r}")
        match["status"] = status
    return fetch_rows(
        RESERVATION_TABLE,
        match,
        "列出容量预留",
        order_by="created_at",
        descending=True,
        limit=max(1, min(int(limit), 200)),
    )


def sum_active_reservations() -> int:
    """全局（跨 Owner）仍有效的未落地预留字节数。

    1 GB 是全局额度，所以这里不能用 owner 过滤；由 SQL 函数 `storage_reserved_total()`
    在数据库内部汇总，避免把整张表拉到应用层。
    """
    data = _call_rpc("storage_reserved_total", {}, "统计未落地预留")
    if isinstance(data, list):
        data = data[0] if data else 0
    if isinstance(data, dict):
        data = data.get("storage_reserved_total") or data.get("sum") or 0
    try:
        return max(0, int(data or 0))
    except (TypeError, ValueError):
        return 0


def delete_reservation(owner_id: str, reservation_id: str) -> bool:
    """物理删除（仅测试清理使用）。

    正常流程永远是「状态流转」而不是删除，保留记录便于排查。
    过期预留由 `reserve_storage_slot()` 在每次调用时自动回收。
    """
    owner_id = require_text(owner_id, "owner_id", max_len=128)
    reservation_id = require_uuid(reservation_id, "reservation_id")
    return (
        delete_rows(
            RESERVATION_TABLE,
            {"id": reservation_id, "owner_id": owner_id},
            "删除容量预留",
        )
        > 0
    )


__all__ = [
    "RESERVATION_STATUSES",
    "RESERVATION_TABLE",
    "QuotaSchemaMissingError",
    "commit_reservation",
    "delete_reservation",
    "get_bucket_usage",
    "get_prefix_usage",
    "get_reservation",
    "is_missing_quota_schema",
    "list_reservations",
    "release_reservation",
    "reserve_slot",
    "sum_active_reservations",
]
