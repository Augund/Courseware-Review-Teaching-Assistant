"""Owner 初始化与 Owner Key 管理。

流程：
  * 首次启动（owners 表为空）：生成 UUID 形式的 owner_id + 随机 Owner Key，
    明文 Key 只返回一次，数据库只存哈希。
  * 绑定新设备：用户输入 Owner Key → 服务端按哈希定位 owner。
  * 轮换 Key：必须由一台已认证设备发起（见 auth.device_auth.regenerate_owner_key）。
"""

from __future__ import annotations

import logging
import uuid
from typing import Any

from auth.tokens import (
    constant_time_equals,
    generate_owner_key,
    hash_token,
    looks_like_owner_key,
    mask_secret,
)
from config.settings import get_settings
from database.supabase_client import (
    ConflictError,
    NotFoundError,
    ValidationError,
    fetch_one,
    fetch_rows,
    insert_row,
    require_text,
    update_rows,
    utc_now_iso,
)

logger = logging.getLogger(__name__)

OWNER_TABLE = "owners"


# ---------------------------------------------------------------------------
# 查询
# ---------------------------------------------------------------------------
def count_owners() -> int:
    """当前系统中 Owner 数量（本项目预期为 1）。"""
    rows = fetch_rows(OWNER_TABLE, {}, "统计 owner 数量", columns="id", limit=200)
    return len(rows)


def get_owner(owner_id: str) -> dict[str, Any] | None:
    owner_id = require_text(owner_id, "owner_id", max_len=128)
    return fetch_one(OWNER_TABLE, {"owner_id": owner_id}, "查询 owner")


def get_single_owner() -> dict[str, Any] | None:
    """取系统中唯一的 Owner（个人应用场景）。"""
    rows = fetch_rows(
        OWNER_TABLE,
        {},
        "查询 owner",
        order_by="created_at",
        descending=False,
        limit=2,
    )
    if not rows:
        return None
    if len(rows) > 1:
        logger.warning("owners 表存在 %d 条记录，get_single_owner() 返回最早的一条", len(rows))
    return rows[0]


def get_owner_by_key(owner_key: str) -> dict[str, Any] | None:
    """按 Owner Key 定位 Owner。Key 不对则返回 None。"""
    if not looks_like_owner_key(owner_key):
        return None
    return fetch_one(
        OWNER_TABLE,
        {"owner_key_hash": hash_token(owner_key)},
        "按 Owner Key 查询 owner",
    )


def verify_owner_key(owner_key: str) -> dict[str, Any] | None:
    """校验 Owner Key，成功返回 owner 行。"""
    return get_owner_by_key(owner_key)


def has_owner_key(owner: dict[str, Any] | None) -> bool:
    return bool(owner and owner.get("owner_key_hash"))


# ---------------------------------------------------------------------------
# 创建与轮换
# ---------------------------------------------------------------------------
def create_owner(owner_key: str | None = None) -> tuple[dict[str, Any], str]:
    """创建 Owner，返回 (owner 行, 明文 Owner Key)。

    明文 Key 不落库，调用方必须只展示一次。
    """
    key = owner_key or generate_owner_key()
    if not looks_like_owner_key(key):
        raise ValidationError("Owner Key 格式非法，应以 ok_ 开头且长度足够")

    payload = {
        "owner_id": str(uuid.uuid4()),
        "owner_key_hash": hash_token(key),
        "owner_key_created_at": utc_now_iso(),
        "last_seen_at": utc_now_iso(),
    }
    owner = insert_row(OWNER_TABLE, payload, "创建 owner（含 Owner Key）")
    logger.info("已创建 owner %s，Owner Key=%s", owner["owner_id"], mask_secret(key))
    return owner, key


def set_owner_key(owner_id: str, owner_key: str | None = None) -> tuple[dict[str, Any], str]:
    """为已存在的 owner 设置/重置 Owner Key（初始化与测试用）。"""
    owner_id = require_text(owner_id, "owner_id", max_len=128)
    key = owner_key or generate_owner_key()
    if not looks_like_owner_key(key):
        raise ValidationError("Owner Key 格式非法")

    rows = update_rows(
        OWNER_TABLE,
        {"owner_key_hash": hash_token(key), "owner_key_created_at": utc_now_iso()},
        {"owner_id": owner_id},
        "设置 Owner Key",
    )
    if not rows:
        raise NotFoundError(f"owner 不存在：{owner_id}")
    return rows[0], key


def rotate_owner_key(owner_id: str) -> str:
    """生成全新 Owner Key 并立即生效，返回明文（只展示一次）。

    旧 Key 立刻失效；已绑定设备不受影响（它们用设备 Token 认证）。
    """
    owner_id = require_text(owner_id, "owner_id", max_len=128)
    _, key = set_owner_key(owner_id)
    logger.info("owner %s 的 Owner Key 已轮换：%s", owner_id, mask_secret(key))
    return key


def bootstrap_owner(bootstrap_key: str | None = None) -> dict[str, Any] | None:
    """首次启动初始化。

    * 已有 Owner → 返回 None（不重复创建）。
    * 若配置了 AUTH_BOOTSTRAP_KEY，必须先提供正确口令，防止"第一个访客成为 Owner"。
    """
    expected = get_settings().auth_bootstrap_key
    if expected:
        provided = (bootstrap_key or "").strip()
        if not provided or not constant_time_equals(provided, expected):
            raise ValidationError("初始化口令不正确，拒绝创建 Owner")

    if count_owners() > 0:
        return None

    try:
        owner, key = create_owner()
    except ConflictError:
        # 并发初始化：另一个请求已经建好，视为已完成
        logger.info("Owner 已被并发请求创建，跳过初始化")
        return None
    return {"owner": owner, "owner_key": key}


__all__ = [
    "OWNER_TABLE",
    "bootstrap_owner",
    "count_owners",
    "create_owner",
    "get_owner",
    "get_owner_by_key",
    "get_single_owner",
    "has_owner_key",
    "rotate_owner_key",
    "set_owner_key",
    "verify_owner_key",
]
