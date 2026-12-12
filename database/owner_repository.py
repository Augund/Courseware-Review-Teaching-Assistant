"""owners 表的访问。

第一阶段只需要「确保 owner 行存在」与「按 owner_id 查询」，用于给
其它表提供外键目标。第二阶段的 Owner Key 绑定会在这个模块上增量扩展，
不会改动已有函数签名。
"""

from __future__ import annotations

from typing import Any

from database.supabase_client import (
    ConflictError,
    fetch_one,
    insert_row,
    require_text,
)

OWNER_ID_MIN_LEN = 6
OWNER_ID_MAX_LEN = 128


def _normalize_owner_id(owner_id: str) -> str:
    return require_text(
        owner_id,
        "owner_id",
        min_len=OWNER_ID_MIN_LEN,
        max_len=OWNER_ID_MAX_LEN,
    )


def get_owner(owner_id: str) -> dict[str, Any] | None:
    """按业务主键 owner_id 查询 owner；不存在返回 None。"""
    return fetch_one("owners", {"owner_id": _normalize_owner_id(owner_id)}, "查询 owner")


def ensure_owner(owner_id: str) -> dict[str, Any]:
    """幂等地保证 owner 存在，返回该行。

    并发下两个请求可能同时插入：捕获唯一约束冲突后重新查询。
    """
    normalized = _normalize_owner_id(owner_id)
    existing = get_owner(normalized)
    if existing is not None:
        return existing

    try:
        return insert_row("owners", {"owner_id": normalized}, "创建 owner")
    except ConflictError:
        row = get_owner(normalized)
        if row is None:  # pragma: no cover - 极端竞态
            raise
        return row


__all__ = ["get_owner", "ensure_owner"]
