"""device_bind_tickets 表的访问：扫码绑定设备的一次性票据。

安全约定：
  * 数据库只存票据与 claim secret 的 sha256，明文只在二维码/手机会话中出现；
  * 所有「改状态」的操作都是**带前置状态的条件更新**，
    用返回行数判断是否真的改成功，避免并发下双写；
  * 领取新设备走 `claim_device_bind_ticket()` RPC（行锁 + 条件更新），
    保证一张票只能产出一台设备。
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from auth.tokens import is_hash
from database.supabase_client import (
    RepositoryError,
    ValidationError,
    fetch_one,
    fetch_rows,
    get_supabase_client,
    insert_row,
    require_text,
    require_uuid,
)
from database.storage_repository import is_missing_quota_schema

logger = logging.getLogger(__name__)

TICKET_TABLE = "device_bind_tickets"

#: 票据状态机
STATE_PENDING = "pending"        # 已生成二维码，等待手机扫码
STATE_REQUESTED = "requested"    # 手机已申请，等待电脑批准
STATE_APPROVED = "approved"      # 电脑已批准，等待手机领取 Token
STATE_CONSUMED = "consumed"      # 已成功绑定
STATE_CANCELLED = "cancelled"    # 主动取消
STATE_EXPIRED = "expired"        # 超时

#: 仍可能继续推进的状态
ACTIVE_STATES = (STATE_PENDING, STATE_REQUESTED, STATE_APPROVED)
#: 终态
FINAL_STATES = (STATE_CONSUMED, STATE_CANCELLED, STATE_EXPIRED)

DEVICE_NAME_MAX = 100
MAX_ACTIVE_TICKETS = 3


class BindingSchemaMissingError(RepositoryError):
    """0005_device_qr_binding.sql 尚未执行。"""


def _translate(exc: Exception, context: str) -> RepositoryError:
    if is_missing_quota_schema(exc) or "device_bind_tickets" in str(exc).lower():
        return BindingSchemaMissingError(
            f"{context} 失败：扫码绑定表/函数不可用。"
            "请先在 Supabase SQL Editor 执行 database/migrations/0005_device_qr_binding.sql。"
            f"（{exc}）"
        )
    return RepositoryError(f"{context} 失败：{exc}")


def _validate_hash(value: str, field: str) -> str:
    text = require_text(value, field, max_len=64)
    if not is_hash(text):
        raise ValidationError(f"{field} 必须是 64 位 sha256 十六进制")
    return text


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _default_active_limit() -> int:
    try:
        from config.settings import get_settings

        return int(get_settings().bind_ticket_active_limit)
    except Exception:  # noqa: BLE001
        return MAX_ACTIVE_TICKETS


# ---------------------------------------------------------------------------
# 创建
# ---------------------------------------------------------------------------
def create_ticket(
    owner_id: str,
    initiator_device_id: str,
    ticket_hash: str,
    *,
    ttl_seconds: int,
) -> dict[str, Any]:
    """插入一张新票据。

    每次创建前先把本 Owner 名下**已过期但仍活跃**的票据标记为 expired，
    保证「活跃票据数」是真实可用的数量。
    """
    owner_id = require_text(owner_id, "owner_id", max_len=128)
    initiator_device_id = require_uuid(initiator_device_id, "initiator_device_id")
    ticket_hash = _validate_hash(ticket_hash, "ticket_hash")
    ttl = max(60, min(int(ttl_seconds), 1800))

    expire_stale(owner_id)

    payload = {
        "owner_id": owner_id,
        "initiator_device_id": initiator_device_id,
        "ticket_hash": ticket_hash,
        "state": STATE_PENDING,
        "expires_at": (_now() + timedelta(seconds=ttl)).isoformat(),
    }
    try:
        return insert_row(TICKET_TABLE, payload, "创建扫码绑定票据")
    except Exception as exc:  # noqa: BLE001
        raise _translate(exc, "创建扫码绑定票据") from exc


# ---------------------------------------------------------------------------
# 读取
# ---------------------------------------------------------------------------
def _client():
    return get_supabase_client()


def _execute(builder, context: str):
    try:
        return builder.execute().data or []
    except Exception as exc:  # noqa: BLE001
        raise _translate(exc, context) from exc


def get_by_hash(ticket_hash: str) -> dict[str, Any] | None:
    """按票据哈希查（手机扫码时用）。"""
    ticket_hash = _validate_hash(ticket_hash, "ticket_hash")
    try:
        return fetch_one(TICKET_TABLE, {"ticket_hash": ticket_hash}, "查询扫码票据")
    except Exception as exc:  # noqa: BLE001
        raise _translate(exc, "查询扫码票据") from exc


def get_for_owner(owner_id: str, ticket_id: str) -> dict[str, Any] | None:
    """按 id 查，必带 owner 过滤（电脑端状态轮询用）。"""
    owner_id = require_text(owner_id, "owner_id", max_len=128)
    ticket_id = require_uuid(ticket_id, "ticket_id")
    try:
        return fetch_one(TICKET_TABLE, {"id": ticket_id, "owner_id": owner_id}, "查询扫码票据")
    except Exception as exc:  # noqa: BLE001
        raise _translate(exc, "查询扫码票据") from exc


def list_for_owner(owner_id: str, *, limit: int = 10) -> list[dict[str, Any]]:
    owner_id = require_text(owner_id, "owner_id", max_len=128)
    try:
        return fetch_rows(
            TICKET_TABLE,
            {"owner_id": owner_id},
            "列出扫码票据",
            order_by="created_at",
            descending=True,
            limit=max(1, min(int(limit), 50)),
        )
    except Exception as exc:  # noqa: BLE001
        raise _translate(exc, "列出扫码票据") from exc


def count_active(owner_id: str) -> int:
    """该 Owner 当前仍可继续的票据数量。"""
    owner_id = require_text(owner_id, "owner_id", max_len=128)
    expire_stale(owner_id)
    rows = fetch_rows(
        TICKET_TABLE,
        {"owner_id": owner_id},
        "统计活跃扫码票据",
        limit=50,
    )
    now = _now()
    return sum(
        1
        for row in rows
        if row.get("state") in ACTIVE_STATES and _is_future(row.get("expires_at"), now)
    )


# ---------------------------------------------------------------------------
# 状态迁移（全部为条件更新，返回是否真的改了）
# ---------------------------------------------------------------------------
def _conditional_update(
    match: dict[str, Any],
    payload: dict[str, Any],
    context: str,
) -> list[dict[str, Any]]:
    builder = _client().table(TICKET_TABLE).update(payload)
    for key, value in match.items():
        builder = builder.eq(key, value)
    return _execute(builder, context)


def mark_requested(
    ticket_hash: str,
    *,
    claim_hash: str,
    device_name: str,
    user_agent: str | None,
) -> dict[str, Any] | None:
    """手机申请绑定：pending → requested（同时写入 claim 哈希与设备名）。"""
    ticket_hash = _validate_hash(ticket_hash, "ticket_hash")
    claim_hash = _validate_hash(claim_hash, "claim_hash")
    device_name = require_text(device_name, "device_name", max_len=DEVICE_NAME_MAX)
    name = device_name.strip()
    if not name:
        raise ValidationError("设备名称不能为空")

    rows = _conditional_update(
        {"ticket_hash": ticket_hash, "state": STATE_PENDING},
        {
            "state": STATE_REQUESTED,
            "claim_hash": claim_hash,
            "requested_device_name": name,
            "requested_user_agent": (user_agent or "")[:500] or None,
            "requested_at": _now().isoformat(),
        },
        "提交绑定申请",
    )
    return rows[0] if rows else None


def mark_approved(owner_id: str, ticket_id: str) -> dict[str, Any] | None:
    """电脑端批准：requested → approved。"""
    owner_id = require_text(owner_id, "owner_id", max_len=128)
    ticket_id = require_uuid(ticket_id, "ticket_id")
    rows = _conditional_update(
        {"id": ticket_id, "owner_id": owner_id, "state": STATE_REQUESTED},
        {"state": STATE_APPROVED, "approved_at": _now().isoformat()},
        "批准绑定申请",
    )
    return rows[0] if rows else None


def mark_rejected(owner_id: str, ticket_id: str) -> dict[str, Any] | None:
    """电脑端拒绝：requested/approved → cancelled（approved 之后也可撤回）。"""
    owner_id = require_text(owner_id, "owner_id", max_len=128)
    ticket_id = require_uuid(ticket_id, "ticket_id")
    for state in (STATE_REQUESTED, STATE_APPROVED):
        rows = _conditional_update(
            {"id": ticket_id, "owner_id": owner_id, "state": state},
            {"state": STATE_CANCELLED, "closed_at": _now().isoformat()},
            "拒绝绑定申请",
        )
        if rows:
            return rows[0]
    return None


def mark_cancelled(owner_id: str, ticket_id: str) -> dict[str, Any] | None:
    """取消（电脑端或手机端）。活跃状态一律作废。"""
    owner_id = require_text(owner_id, "owner_id", max_len=128)
    ticket_id = require_uuid(ticket_id, "ticket_id")
    for state in ACTIVE_STATES:
        rows = _conditional_update(
            {"id": ticket_id, "owner_id": owner_id, "state": state},
            {"state": STATE_CANCELLED, "closed_at": _now().isoformat()},
            "取消扫码绑定",
        )
        if rows:
            return rows[0]
    return get_for_owner(owner_id, ticket_id)


def cancel_by_hash(ticket_hash: str) -> bool:
    """手机端取消自己刚扫的票据（只能取消 pending/requested）。"""
    ticket_hash = _validate_hash(ticket_hash, "ticket_hash")
    for state in (STATE_PENDING, STATE_REQUESTED):
        rows = _conditional_update(
            {"ticket_hash": ticket_hash, "state": state},
            {"state": STATE_CANCELLED, "closed_at": _now().isoformat()},
            "取消扫码绑定",
        )
        if rows:
            return True
    return False


def cancel_active_for_device(owner_id: str, device_id: str) -> int:
    """撤销设备时，把由它发起的未完成票据一并作废。"""
    owner_id = require_text(owner_id, "owner_id", max_len=128)
    device_id = require_uuid(device_id, "device_id")
    count = 0
    for state in ACTIVE_STATES:
        rows = _conditional_update(
            {"owner_id": owner_id, "initiator_device_id": device_id, "state": state},
            {"state": STATE_CANCELLED, "closed_at": _now().isoformat()},
            "作废设备发起的绑定票据",
        )
        count += len(rows)
    return count


def expire_stale(owner_id: str) -> int:
    """把该 Owner 名下已过期但仍活跃的票据标记为 expired。"""
    owner_id = require_text(owner_id, "owner_id", max_len=128)
    now_iso = _now().isoformat()
    count = 0
    for state in ACTIVE_STATES:
        rows = _execute(
            _client()
            .table(TICKET_TABLE)
            .update({"state": STATE_EXPIRED, "closed_at": now_iso})
            .eq("owner_id", owner_id)
            .eq("state", state)
            .lt("expires_at", now_iso),
            "回收过期扫码票据",
        )
        count += len(rows) if isinstance(rows, list) else 0
    return count


# ---------------------------------------------------------------------------
# 领取新设备（RPC）
# ---------------------------------------------------------------------------
def claim_device(
    ticket_hash: str,
    claim_hash: str,
    device_token_hash: str,
) -> dict[str, Any] | None:
    """把已批准的票据换成一台新设备；失败返回 None。

    原子性由 `claim_device_bind_ticket()` 保证（行锁 + 条件更新）：
    同一张票最多产出 1 台设备，重复调用只会拿到空结果。
    """
    ticket_hash = _validate_hash(ticket_hash, "ticket_hash")
    claim_hash = _validate_hash(claim_hash, "claim_hash")
    device_token_hash = _validate_hash(device_token_hash, "device_token_hash")

    client = _client()
    try:
        response = client.rpc(
            "claim_device_bind_ticket",
            {
                "p_ticket_hash": ticket_hash,
                "p_claim_hash": claim_hash,
                "p_device_token_hash": device_token_hash,
            },
        ).execute()
    except Exception as exc:  # noqa: BLE001
        raise _translate(exc, "领取新设备") from exc

    data = getattr(response, "data", None)
    row: dict[str, Any] = {}
    if isinstance(data, list):
        row = data[0] if data else {}
    elif isinstance(data, dict):
        row = data

    if not row or not row.get("device_id"):
        return None
    return {
        "owner_id": row.get("owner_id"),
        "device_id": str(row["device_id"]),
        "device_name": row.get("device_name"),
    }


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------
def _is_future(value: Any, now: datetime) -> bool:
    if value is None:
        return False
    try:
        if isinstance(value, datetime):
            parsed = value
        else:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return False
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed > now


def public_ticket_view(ticket: dict[str, Any] | None) -> dict[str, Any] | None:
    """脱敏后的票据信息：**不含任何哈希**。"""
    if ticket is None:
        return None
    return {
        "id": ticket.get("id"),
        "state": ticket.get("state"),
        "device_name": ticket.get("requested_device_name"),
        "user_agent": ticket.get("requested_user_agent"),
        "created_at": ticket.get("created_at"),
        "expires_at": ticket.get("expires_at"),
        "requested_at": ticket.get("requested_at"),
        "approved_at": ticket.get("approved_at"),
        "result_device_id": ticket.get("result_device_id"),
    }


__all__ = [
    "ACTIVE_STATES",
    "BindingSchemaMissingError",
    "FINAL_STATES",
    "MAX_ACTIVE_TICKETS",
    "STATE_APPROVED",
    "STATE_CANCELLED",
    "STATE_CONSUMED",
    "STATE_EXPIRED",
    "STATE_PENDING",
    "STATE_REQUESTED",
    "TICKET_TABLE",
    "cancel_active_for_device",
    "cancel_by_hash",
    "claim_device",
    "count_active",
    "create_ticket",
    "expire_stale",
    "get_by_hash",
    "get_for_owner",
    "list_for_owner",
    "mark_approved",
    "mark_cancelled",
    "mark_rejected",
    "mark_requested",
    "public_ticket_view",
]
