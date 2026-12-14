"""设备绑定与身份解析。

核心原则：
  * owner_id 只由服务端从设备 Token 解析得到，绝不接受前端传入。
  * 绑定装新设备必须提供 Owner Key；之后的日常访问只认设备 Token。
  * 撤销后立刻失效（每次请求都查 revoked_at），其他设备不受影响。
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from auth import cookie_manager
from auth.models import (
    AuthError,
    AuthRequiredError,
    BindResult,
    DeviceRevokedError,
    InvalidDeviceTokenError,
    InvalidOwnerKeyError,
    OwnerContext,
)
from auth.owner_manager import rotate_owner_key, verify_owner_key
from auth.tokens import (
    generate_device_token,
    hash_token,
    looks_like_device_token,
    looks_like_owner_key,
    mask_secret,
)
from database import device_repository as devices
from database.supabase_client import ConflictError, ValidationError

logger = logging.getLogger(__name__)

#: 设备活跃时间的最小更新间隔（避免每次 rerun 都写库）
LAST_SEEN_THROTTLE = timedelta(minutes=2)


# ---------------------------------------------------------------------------
# 绑定
# ---------------------------------------------------------------------------
def bind_device(
    owner_key: str,
    device_name: str,
    *,
    user_agent: str | None = None,
) -> BindResult:
    """用 Owner Key 绑定一台新设备。

    成功返回的 device_token 只会出现这一次，调用方必须立刻写入浏览器凭证。
    """
    key = (owner_key or "").strip()
    if not key:
        raise InvalidOwnerKeyError("请输入 Owner Key")
    if not looks_like_owner_key(key):
        # 格式不对也走统一错误，避免泄露"什么样的 Key 才合法"
        raise InvalidOwnerKeyError("Owner Key 不正确")

    device_name = (device_name or "").strip()
    if not device_name:
        raise ValidationError("请填写设备名称")
    if len(device_name) > devices.DEVICE_NAME_MAX:
        raise ValidationError(f"设备名称不能超过 {devices.DEVICE_NAME_MAX} 个字符")

    owner = verify_owner_key(key)
    if owner is None:
        logger.warning("绑定失败：Owner Key 不匹配（%s）", mask_secret(key))
        raise InvalidOwnerKeyError("Owner Key 不正确")

    token = generate_device_token()
    token_hash = hash_token(token)

    try:
        device = devices.create_device(
            owner_id=owner["owner_id"],
            device_name=device_name,
            token_hash=token_hash,
            user_agent=user_agent,
        )
    except ConflictError:
        # 256 位随机串碰撞概率可忽略，但按"重试一次"处理更稳妥
        token = generate_device_token()
        device = devices.create_device(
            owner_id=owner["owner_id"],
            device_name=device_name,
            token_hash=hash_token(token),
            user_agent=user_agent,
        )

    logger.info(
        "设备已绑定：owner=%s device=%s name=%r token=%s",
        owner["owner_id"],
        device["id"],
        device_name,
        mask_secret(token),
    )
    return BindResult(
        owner_id=owner["owner_id"],
        device_id=device["id"],
        device_name=device_name,
        device_token=token,
    )


# ---------------------------------------------------------------------------
# 验证
# ---------------------------------------------------------------------------
def verify_device(device_token: str, *, touch: bool = True) -> OwnerContext:
    """校验设备 Token，返回认证上下文。

    失败时抛异常（而不是返回 None），让调用方能区分
    「没有 Token」「Token 无效」「设备已撤销」三种情况。
    """
    token = (device_token or "").strip()
    if not token or not looks_like_device_token(token):
        raise InvalidDeviceTokenError("设备凭证格式无效")

    row = devices.get_device_by_token_hash(hash_token(token))
    if row is None:
        raise InvalidDeviceTokenError("设备凭证无效")

    if row.get("revoked_at"):
        logger.info("已撤销的设备尝试访问：%s", row.get("id"))
        raise DeviceRevokedError("该设备已被撤销，请使用 Owner Key 重新绑定")

    if touch and _should_touch(row.get("last_seen_at")):
        try:
            devices.update_last_seen(row["id"])
        except Exception as exc:  # noqa: BLE001 - 活跃时间更新失败不应阻断访问
            logger.warning("更新 last_seen_at 失败：%s", exc)

    return OwnerContext(
        owner_id=row["owner_id"],
        device_id=row["id"],
        device_name=row.get("device_name"),
    )


def _should_touch(last_seen_at: Any) -> bool:
    """距离上次记录超过阈值才写库。"""
    if not last_seen_at:
        return True
    try:
        if isinstance(last_seen_at, datetime):
            previous = last_seen_at
        else:
            text = str(last_seen_at).replace("Z", "+00:00")
            previous = datetime.fromisoformat(text)
        if previous.tzinfo is None:
            previous = previous.replace(tzinfo=timezone.utc)
    except (ValueError, TypeError):
        return True
    return datetime.now(timezone.utc) - previous > LAST_SEEN_THROTTLE


# ---------------------------------------------------------------------------
# 当前身份
# ---------------------------------------------------------------------------
def get_current_owner() -> OwnerContext | None:
    """从浏览器凭证解析当前身份；未绑定/已撤销返回 None。

    注意：这个函数每次脚本运行都会被调用，所以不做跨用户缓存，
    避免流式应用里不同访客互相串号。
    """
    token, source = cookie_manager.read_token_with_source()
    if not token:
        return None
    try:
        ctx = verify_device(token)
    except AuthError as exc:
        _remember_auth_error(str(exc))
        return None

    # 如果这次是靠 URL 参数进来的，但 Cookie 其实已经写好（例如换过浏览器、
    # 或用户把链接发给自己），把地址栏里的 Token 清掉，减少泄露面。
    if source == "query" and cookie_manager.cookie_present():
        cookie_manager.remove_query_token()
    return ctx


def require_owner() -> OwnerContext:
    """要求已认证，否则抛 AuthRequiredError。"""
    ctx = get_current_owner()
    if ctx is None:
        raise AuthRequiredError("当前设备未绑定，请先输入 Owner Key")
    return ctx


def _remember_auth_error(message: str) -> None:
    """把失败原因暂存到 session_state，供 UI 提示（不影响安全）。"""
    try:
        import streamlit as st

        st.session_state["auth_error"] = message
    except Exception:  # noqa: BLE001 - 非 Streamlit 环境忽略
        pass


def pop_auth_error() -> str | None:
    """取出并清除上一次的认证错误提示。"""
    try:
        import streamlit as st

        return st.session_state.pop("auth_error", None)
    except Exception:  # noqa: BLE001
        return None


# ---------------------------------------------------------------------------
# 设备管理
# ---------------------------------------------------------------------------
def get_bound_devices(ctx: OwnerContext, *, include_revoked: bool = True) -> list[dict[str, Any]]:
    """列出当前 Owner 的设备（已剔除 Token 哈希）。"""
    _ensure_authenticated(ctx)
    rows = devices.list_devices(ctx.owner_id, include_revoked=include_revoked)
    return [devices.public_device_view(row) for row in rows]


def revoke_device(ctx: OwnerContext, device_id: str) -> dict[str, Any]:
    """撤销指定设备。撤销后该设备的 Token 立即失效。"""
    _ensure_authenticated(ctx)
    row = devices.revoke_device(device_id, ctx.owner_id)
    logger.info("设备已撤销：owner=%s device=%s", ctx.owner_id, device_id)
    _cancel_bind_tickets(ctx.owner_id, device_id)
    return devices.public_device_view(row)


def _cancel_bind_tickets(owner_id: str, device_id: str) -> None:
    """撤销设备时，把它发起的扫码绑定票据一并作废。

    失败只记日志：不能因为清理票据失败而让“撤销设备”看起来没生效。
    """
    try:
        from services.device_binding_service import on_device_revoked

        on_device_revoked(owner_id, device_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("作废该设备的扫码绑定票据失败：%s", exc)


def unbind_current_device(ctx: OwnerContext) -> bool:
    """主动解绑当前设备（相当于退出登录）。"""
    _ensure_authenticated(ctx)
    if not ctx.device_id:
        return False
    devices.revoke_device(ctx.device_id, ctx.owner_id)
    _cancel_bind_tickets(ctx.owner_id, ctx.device_id)
    cookie_manager.clear_token()
    return True


def regenerate_owner_key(ctx: OwnerContext) -> str:
    """重新生成 Owner Key（受保护：必须是已认证设备发起）。"""
    _ensure_authenticated(ctx)
    new_key = rotate_owner_key(ctx.owner_id)
    logger.info("Owner Key 已由设备 %s 触发轮换", ctx.device_id)
    return new_key


def _ensure_authenticated(ctx: OwnerContext | None) -> None:
    if ctx is None or not ctx.authenticated:
        raise AuthRequiredError("需要已认证的设备身份")


def get_device_detail(ctx: OwnerContext, device_id: str) -> dict[str, Any] | None:
    """查看单台设备（含归属校验）。"""
    _ensure_authenticated(ctx)
    row = devices.get_device(device_id, ctx.owner_id)
    return devices.public_device_view(row) if row else None


__all__ = [
    "LAST_SEEN_THROTTLE",
    "bind_device",
    "get_bound_devices",
    "get_current_owner",
    "get_device_detail",
    "pop_auth_error",
    "regenerate_owner_key",
    "require_owner",
    "revoke_device",
    "unbind_current_device",
    "verify_device",
]
