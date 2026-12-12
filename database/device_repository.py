"""devices 表访问：设备绑定记录。

安全约定：
  * 只存 device_token 的 sha256 哈希，绝不存明文。
  * 查询一律带 owner_id（服务端用 service_role 会绕过 RLS）。
  * 撤销设备是软删除（revoked_at），保留审计痕迹。
"""

from __future__ import annotations

from typing import Any

from auth.tokens import is_hash
from database.supabase_client import (
    NotFoundError,
    ValidationError,
    delete_rows,
    fetch_one,
    fetch_rows,
    insert_row,
    require_text,
    require_uuid,
    update_rows,
    utc_now_iso,
)

DEVICE_TABLE = "devices"

DEVICE_NAME_MIN = 1
DEVICE_NAME_MAX = 100


def _validate_device_name(device_name: str) -> str:
    return require_text(
        device_name,
        "device_name",
        min_len=DEVICE_NAME_MIN,
        max_len=DEVICE_NAME_MAX,
    )


def _validate_token_hash(token_hash: str) -> str:
    text = require_text(token_hash, "device_token_hash", max_len=64)
    if not is_hash(text):
        raise ValidationError("device_token_hash 必须是 64 位小写 sha256 十六进制")
    return text


def create_device(
    owner_id: str,
    device_name: str,
    token_hash: str,
    *,
    user_agent: str | None = None,
) -> dict[str, Any]:
    """插入一条设备记录（owner 必须已存在）。"""
    owner_id = require_text(owner_id, "owner_id", max_len=128)
    payload: dict[str, Any] = {
        "owner_id": owner_id,
        "device_name": _validate_device_name(device_name),
        "device_token_hash": _validate_token_hash(token_hash),
    }
    if user_agent:
        payload["user_agent"] = str(user_agent)[:500]
    return insert_row(DEVICE_TABLE, payload, "创建设备记录")


def get_device_by_token_hash(token_hash: str) -> dict[str, Any] | None:
    """按 Token 哈希反查设备（登录态解析的唯一入口）。"""
    return fetch_one(
        DEVICE_TABLE,
        {"device_token_hash": _validate_token_hash(token_hash)},
        "按 Token 哈希查询设备",
    )


def get_device(device_id: str, owner_id: str | None = None) -> dict[str, Any] | None:
    """按 id 查询设备；传 owner_id 时同时校验归属。"""
    match: dict[str, Any] = {"id": require_uuid(device_id, "device_id")}
    if owner_id is not None:
        match["owner_id"] = require_text(owner_id, "owner_id", max_len=128)
    return fetch_one(DEVICE_TABLE, match, "查询设备")


def list_devices(
    owner_id: str,
    *,
    include_revoked: bool = True,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """列出某 owner 的设备，最新绑定在前。

    注意：返回值包含 device_token_hash，展示层必须剔除。
    """
    owner_id = require_text(owner_id, "owner_id", max_len=128)
    rows = fetch_rows(
        DEVICE_TABLE,
        {"owner_id": owner_id},
        "列出设备",
        order_by="created_at",
        descending=True,
        limit=max(1, min(int(limit), 200)),
    )
    if include_revoked:
        return rows
    return [row for row in rows if not row.get("revoked_at")]


def public_device_view(row: dict[str, Any]) -> dict[str, Any]:
    """脱敏后的设备信息，供 UI 展示。"""
    return {
        "id": row.get("id"),
        "device_name": row.get("device_name"),
        "created_at": row.get("created_at"),
        "last_seen_at": row.get("last_seen_at"),
        "revoked_at": row.get("revoked_at"),
        "user_agent": row.get("user_agent"),
        "is_active": not row.get("revoked_at"),
    }


def update_last_seen(device_id: str) -> dict[str, Any] | None:
    """更新最后访问时间。"""
    device_id = require_uuid(device_id, "device_id")
    rows = update_rows(
        DEVICE_TABLE,
        {"last_seen_at": utc_now_iso()},
        {"id": device_id},
        "更新设备活跃时间",
    )
    return rows[0] if rows else None


def revoke_device(device_id: str, owner_id: str) -> dict[str, Any]:
    """撤销设备（幂等：已撤销则原样返回）。"""
    device_id = require_uuid(device_id, "device_id")
    owner_id = require_text(owner_id, "owner_id", max_len=128)

    device = get_device(device_id, owner_id)
    if device is None:
        raise NotFoundError(f"设备不存在或不属于该 owner：{device_id}")
    if device.get("revoked_at"):
        return device

    rows = update_rows(
        DEVICE_TABLE,
        {"revoked_at": utc_now_iso()},
        {"id": device_id, "owner_id": owner_id},
        "撤销设备",
    )
    if not rows:
        raise NotFoundError(f"撤销失败，设备不存在：{device_id}")
    return rows[0]


def revoke_all_devices(owner_id: str, *, except_device_id: str | None = None) -> int:
    """撤销该 owner 的全部设备（可选保留当前设备）。"""
    owner_id = require_text(owner_id, "owner_id", max_len=128)
    count = 0
    for row in list_devices(owner_id):
        if row.get("revoked_at"):
            continue
        if except_device_id and row["id"] == except_device_id:
            continue
        revoke_device(row["id"], owner_id)
        count += 1
    return count


def delete_device(device_id: str, owner_id: str) -> bool:
    """物理删除设备（仅测试清理使用）。"""
    device_id = require_uuid(device_id, "device_id")
    owner_id = require_text(owner_id, "owner_id", max_len=128)
    return delete_rows(
        DEVICE_TABLE,
        {"id": device_id, "owner_id": owner_id},
        "删除设备",
    ) > 0


def count_active_devices(owner_id: str) -> int:
    return len(list_devices(owner_id, include_revoked=False))


__all__ = [
    "DEVICE_TABLE",
    "count_active_devices",
    "create_device",
    "delete_device",
    "get_device",
    "get_device_by_token_hash",
    "list_devices",
    "public_device_view",
    "revoke_all_devices",
    "revoke_device",
    "update_last_seen",
]
