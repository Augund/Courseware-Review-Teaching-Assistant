"""会话与消息的服务层（UI 唯一入口）。

为什么还要这一层：
  * UI 不应直接拼 repository 调用，也不应自己判断归属；
  * 所有函数都过 `auth.guards`，保证 owner 隔离；
  * 后续换存储实现只改这里。
"""

from __future__ import annotations

import logging

from auth.guards import require_session
from auth.models import OwnerContext
from database import chat_repository
from database.supabase_client import ValidationError

logger = logging.getLogger(__name__)


def list_sessions(ctx: OwnerContext, *, limit: int = 50) -> list[dict]:
    """当前 Owner 的会话列表（已排除软删除）。"""
    return chat_repository.get_sessions(ctx.owner_id, limit=limit)


def get_session(ctx: OwnerContext, session_id: str) -> dict:
    return require_session(session_id, ctx)


def create_session(ctx: OwnerContext, title: str | None = None) -> dict:
    return chat_repository.create_session(ctx.owner_id, title=title or "新的复习会话")


def rename_session(ctx: OwnerContext, session_id: str, title: str) -> dict:
    require_session(session_id, ctx)
    return chat_repository.update_session(session_id, ctx.owner_id, title=title)


def archive_session(ctx: OwnerContext, session_id: str) -> dict:
    require_session(session_id, ctx)
    return chat_repository.update_session(session_id, ctx.owner_id, status="archived")


def delete_session(ctx: OwnerContext, session_id: str) -> bool:
    """删除会话（软删除，聊天记录可恢复）。"""
    require_session(session_id, ctx)
    return chat_repository.delete_session(session_id, ctx.owner_id)


def list_messages(
    ctx: OwnerContext, session_id: str, *, limit: int | None = None
) -> list[dict]:
    require_session(session_id, ctx)
    return chat_repository.get_messages(session_id, ctx.owner_id, limit=limit)


def add_message(
    ctx: OwnerContext,
    session_id: str,
    role: str,
    content: str,
    message_type: str = "text",
) -> dict:
    """追加一条聊天记录。

    空内容直接跳过（避免模型返回空串时污染历史）。
    """
    content = (content or "").strip()
    if not content:
        raise ValidationError("消息内容为空")
    require_session(session_id, ctx)
    return chat_repository.save_message(
        ctx.owner_id, session_id, role, content, message_type
    )


def try_add_message(
    ctx: OwnerContext,
    session_id: str,
    role: str,
    content: str,
    message_type: str = "text",
) -> dict | None:
    """追加消息，但失败时只记日志（不阻断主流程）。"""
    try:
        return add_message(ctx, session_id, role, content, message_type)
    except Exception as exc:  # noqa: BLE001
        logger.warning("保存消息失败：%s", exc)
        return None


__all__ = [
    "add_message",
    "archive_session",
    "create_session",
    "delete_session",
    "get_session",
    "list_messages",
    "list_sessions",
    "rename_session",
    "try_add_message",
]
