"""chat_sessions / chat_messages 的数据访问。

所有函数都强制带 owner_id：服务端使用 service_role key 会绕过 RLS，
所以「只能看到自己的数据」必须由这里的过滤条件保证。
"""

from __future__ import annotations

from typing import Any, Literal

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
    whitelist_fields,
)

SESSION_TABLE = "chat_sessions"
MESSAGE_TABLE = "chat_messages"

#: 允许通过 update_session() 修改的字段（禁止改 id / owner_id / created_at）
SESSION_UPDATABLE = ("title", "current_stage", "status")

SESSION_STAGES = {"idle", "outline", "quiz", "awaiting_answers", "grading", "done"}
SESSION_STATUSES = {"active", "archived", "deleted"}

MESSAGE_ROLES = {"system", "user", "assistant", "tool"}
MESSAGE_TYPES = {"text", "outline", "quiz", "grading", "system_event"}


# ---------------------------------------------------------------------------
# 会话
# ---------------------------------------------------------------------------
def create_session(
    owner_id: str,
    title: str | None = None,
    current_stage: str = "idle",
) -> dict[str, Any]:
    """创建复习会话。owner 必须已存在（外键要求）。"""
    owner_id = require_text(owner_id, "owner_id", max_len=128)
    title = require_text(title or "新的复习会话", "title", max_len=200)
    if current_stage not in SESSION_STAGES:
        raise ValidationError(f"current_stage 不合法：{current_stage!r}")

    return insert_row(
        SESSION_TABLE,
        {"owner_id": owner_id, "title": title, "current_stage": current_stage},
        "创建复习会话",
    )


def get_sessions(
    owner_id: str,
    *,
    status: Literal["active", "archived", "deleted"] | None = None,
    include_deleted: bool = False,
    limit: int = 50,
    offset: int = 0,
) -> list[dict[str, Any]]:
    """列出某个 owner 的会话，按 updated_at 倒序。"""
    owner_id = require_text(owner_id, "owner_id", max_len=128)
    if status is not None and status not in SESSION_STATUSES:
        raise ValidationError(f"status 不合法：{status!r}")

    match: dict[str, Any] = {"owner_id": owner_id}
    neq: dict[str, Any] = {}
    if status is not None:
        match["status"] = status
    elif not include_deleted:
        neq["status"] = "deleted"

    limit = max(1, min(int(limit), 200))
    return fetch_rows(
        SESSION_TABLE,
        match,
        "查询会话列表",
        neq=neq or None,
        order_by="updated_at",
        descending=True,
        limit=limit,
        offset=max(0, int(offset)),
    )


def get_session(
    session_id: str,
    owner_id: str,
    *,
    include_deleted: bool = False,
) -> dict[str, Any] | None:
    """按 id 取单个会话；属于别的 owner 或已软删除则返回 None。"""
    session_id = require_uuid(session_id, "session_id")
    owner_id = require_text(owner_id, "owner_id", max_len=128)

    row = fetch_one(
        SESSION_TABLE,
        {"id": session_id, "owner_id": owner_id},
        "查询会话",
    )
    if row is None:
        return None
    if not include_deleted and row.get("status") == "deleted":
        return None
    return row


def update_session(session_id: str, owner_id: str, **fields: Any) -> dict[str, Any]:
    """更新会话的可变字段，返回更新后的整行。"""
    session_id = require_uuid(session_id, "session_id")
    owner_id = require_text(owner_id, "owner_id", max_len=128)
    payload = whitelist_fields(fields, SESSION_UPDATABLE, "更新会话")

    if "title" in payload:
        payload["title"] = require_text(payload["title"], "title", max_len=200)
    if "status" in payload and payload["status"] not in SESSION_STATUSES:
        raise ValidationError(f"status 不合法：{payload['status']!r}")
    if "current_stage" in payload and payload["current_stage"] not in SESSION_STAGES:
        raise ValidationError(f"current_stage 不合法：{payload['current_stage']!r}")

    rows = update_rows(
        SESSION_TABLE,
        payload,
        {"id": session_id, "owner_id": owner_id},
        "更新会话",
    )
    if not rows:
        raise NotFoundError(f"会话不存在或不属于该 owner：{session_id}")
    return rows[0]


def delete_session(session_id: str, owner_id: str, *, hard: bool = False) -> bool:
    """删除会话。

    默认软删除（status='deleted'），因为聊天记录与复习记录往往是证据，
    误删后仍可恢复；hard=True 才会物理删除（会级联删除消息与复习记录）。
    """
    session_id = require_uuid(session_id, "session_id")
    owner_id = require_text(owner_id, "owner_id", max_len=128)
    match = {"id": session_id, "owner_id": owner_id}

    if hard:
        return delete_rows(SESSION_TABLE, match, "物理删除会话") > 0

    rows = update_rows(
        SESSION_TABLE,
        {"status": "deleted"},
        match,
        "软删除会话",
    )
    return bool(rows)


# ---------------------------------------------------------------------------
# 消息
# ---------------------------------------------------------------------------
def save_message(
    owner_id: str,
    session_id: str,
    role: str,
    content: str,
    message_type: str = "text",
) -> dict[str, Any]:
    """保存一条消息。session 必须属于同一 owner（由外键 + 显式校验双重保证）。"""
    owner_id = require_text(owner_id, "owner_id", max_len=128)
    session_id = require_uuid(session_id, "session_id")

    if role not in MESSAGE_ROLES:
        raise ValidationError(f"role 不合法：{role!r}，允许：{sorted(MESSAGE_ROLES)}")
    if message_type not in MESSAGE_TYPES:
        raise ValidationError(
            f"message_type 不合法：{message_type!r}，允许：{sorted(MESSAGE_TYPES)}"
        )
    content = require_text(content, "content", max_len=2_000_000)

    # 先确认会话归属，避免把消息写进别人的会话
    if get_session(session_id, owner_id, include_deleted=True) is None:
        raise NotFoundError(f"会话不存在或不属于该 owner：{session_id}")

    return insert_row(
        MESSAGE_TABLE,
        {
            "owner_id": owner_id,
            "session_id": session_id,
            "role": role,
            "content": content,
            "message_type": message_type,
        },
        "保存消息",
    )


def get_messages(
    session_id: str,
    owner_id: str,
    *,
    limit: int | None = None,
    ascending: bool = True,
) -> list[dict[str, Any]]:
    """按时间顺序取会话消息。多设备渲染时顺序一致。"""
    session_id = require_uuid(session_id, "session_id")
    owner_id = require_text(owner_id, "owner_id", max_len=128)

    rows = fetch_rows(
        MESSAGE_TABLE,
        {"session_id": session_id, "owner_id": owner_id},
        "查询消息",
        order_by="created_at",
        descending=not ascending,
        limit=limit,
    )
    return rows


def delete_messages(session_id: str, owner_id: str) -> int:
    """删除某个会话下的全部消息（仅在物理清理时使用）。"""
    session_id = require_uuid(session_id, "session_id")
    owner_id = require_text(owner_id, "owner_id", max_len=128)
    return delete_rows(
        MESSAGE_TABLE,
        {"session_id": session_id, "owner_id": owner_id},
        "删除会话消息",
    )


__all__ = [
    "SESSION_UPDATABLE",
    "SESSION_STAGES",
    "SESSION_STATUSES",
    "MESSAGE_ROLES",
    "MESSAGE_TYPES",
    "create_session",
    "get_sessions",
    "get_session",
    "update_session",
    "delete_session",
    "save_message",
    "get_messages",
    "delete_messages",
]
