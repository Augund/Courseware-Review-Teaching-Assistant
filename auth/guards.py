"""资源归属校验（第二阶段的权限核心）。

为什么需要这一层：
  服务端使用 service_role key，它 **BYPASSRLS**，数据库不会替我们做归属判断。
  因此每次操作资源前，必须显式校验「这个 session / file / review 是否属于
  当前设备解析出来的 owner_id」。

约定：
  * 所有函数都接收 OwnerContext，绝不接收前端传来的 owner_id。
  * 资源不存在与无权访问返回同一个错误，避免通过错误信息枚举他人数据。
"""

from __future__ import annotations

from typing import Any

from auth.models import AuthRequiredError, OwnerContext, PermissionDeniedError
from database import chat_repository, file_repository, review_repository


def ensure_authenticated(ctx: OwnerContext | None) -> OwnerContext:
    """确认上下文来自已验证设备。"""
    if ctx is None or not ctx.authenticated:
        raise AuthRequiredError("需要已认证的设备身份")
    return ctx


def reject_foreign_owner(supplied_owner_id: Any, ctx: OwnerContext) -> None:
    """如果调用方（前端）传了 owner_id，必须与服务端解析结果一致。

    owner_id 永远不该由前端决定；这里显式拒绝不一致的传参，
    让"越权尝试"变成可见的错误而不是静默失败。
    """
    ensure_authenticated(ctx)
    if supplied_owner_id is None:
        return
    if str(supplied_owner_id) != ctx.owner_id:
        raise PermissionDeniedError("owner_id 与服务端身份不一致，拒绝访问")


def require_session(session_id: str, ctx: OwnerContext) -> dict[str, Any]:
    """确认会话属于当前 Owner，返回会话行。"""
    ensure_authenticated(ctx)
    row = chat_repository.get_session(session_id, ctx.owner_id, include_deleted=True)
    if row is None:
        raise PermissionDeniedError("会话不存在或无权访问")
    return row


def require_file(file_id: str, ctx: OwnerContext) -> dict[str, Any]:
    """确认课件元数据属于当前 Owner，返回该行。"""
    ensure_authenticated(ctx)
    row = file_repository.get_file_metadata(file_id, ctx.owner_id)
    if row is None:
        raise PermissionDeniedError("文件不存在或无权访问")
    return row


def require_review(review_id: str, ctx: OwnerContext) -> dict[str, Any]:
    """确认复习记录属于当前 Owner，返回该行。"""
    ensure_authenticated(ctx)
    row = review_repository.get_review_record(ctx.owner_id, review_id=review_id)
    if row is None:
        raise PermissionDeniedError("复习记录不存在或无权访问")
    return row


def require_storage_path(storage_path: str, ctx: OwnerContext) -> str:
    """确认 Storage 对象路径位于当前 Owner 的目录下。

    路径规范是 {owner_id}/{session_id}/{filename}，因此必须以
    f"{owner_id}/" 开头；同时拒绝 .. 等路径穿越。
    """
    ensure_authenticated(ctx)
    path = (storage_path or "").strip()

    if not path:
        raise PermissionDeniedError("文件路径为空")
    if ".." in path or path.startswith("/"):
        raise PermissionDeniedError("文件路径非法")
    if not path.startswith(f"{ctx.owner_id}/"):
        raise PermissionDeniedError("文件不属于当前 Owner")
    return path


def require_session_message(message_row: dict[str, Any], ctx: OwnerContext) -> dict[str, Any]:
    """确认消息行属于当前 Owner（防御性校验，通常由查询条件保证）。"""
    ensure_authenticated(ctx)
    if message_row.get("owner_id") != ctx.owner_id:
        raise PermissionDeniedError("消息不属于当前 Owner")
    return message_row


__all__ = [
    "ensure_authenticated",
    "reject_foreign_owner",
    "require_file",
    "require_review",
    "require_session",
    "require_session_message",
    "require_storage_path",
]
