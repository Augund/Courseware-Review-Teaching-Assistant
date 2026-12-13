"""扫码绑定设备的业务层。

完整流程（电脑端与手机端是两个独立的 Streamlit 会话）：

  电脑（已认证设备）                     手机（未绑定）
  --------------------------------      ------------------------------
  1. request_ticket()  → 二维码/链接
  2. 轮询 status()
                                        3. 扫码打开链接 → inspect_ticket()
                                        4. submit_request() → 状态 requested
                                                                            （手机得到 claim_secret）
  5. approve()  → 状态 approved
                                        6. claim() → 新 Device Token → 已绑定
  7. 轮询 status() → consumed

安全要点：
  * 二维码（链接）里只有一次性票据，**不含** Owner Key / Device Token；
  * 票据 5 分钟过期、只能用一次；
  * 光有二维码不能完成绑定：必须由发起绑定的电脑审批；
  * 批准后真正领 Token 还需要只存在于手机浏览器会话里的 claim secret；
  * 每台新设备都会得到**独立的** Device Token，与电脑的 Token 无关；
  * 任何时刻都可以取消/撤销，撤销设备会连带作废它发起的票据。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlencode

from auth import device_auth
from auth.guards import ensure_authenticated
from auth.models import AuthRequiredError, BindResult, OwnerContext, PermissionDeniedError
from auth.tokens import (
    generate_bind_claim,
    generate_bind_ticket,
    generate_device_token,
    hash_token,
    looks_like_bind_claim,
    looks_like_bind_ticket,
)
from config.settings import get_settings
from database import device_binding_repository as tickets
from database import device_repository
from database.supabase_client import ValidationError

logger = logging.getLogger(__name__)

#: 查询参数名（手机扫码打开的链接形如 ?bind_ticket=bt_xxx）
QUERY_PARAM = "bind_ticket"

#: 用户可见的错误文案（避免泄露内部细节，也避免暗示“票据是否存在”）
MSG_INVALID = "绑定链接无效或已过期，请在电脑上重新生成二维码。"
MSG_EXHAUSTED = "绑定请求过多，请稍后再试或先在电脑上取消旧二维码。"


class BindingError(RuntimeError):
    """扫码绑定失败（可直接展示给用户）。"""


@dataclass(frozen=True)
class TicketHandle:
    """电脑端创建票据后拿到的东西。raw_ticket 只用于拼二维码。"""

    ticket_id: str
    raw_ticket: str
    url: str
    expires_at: Any
    ttl_seconds: int

    def remaining_seconds(self, *, now: datetime | None = None) -> int:
        return remaining_seconds(self.expires_at, now=now)


# ---------------------------------------------------------------------------
# 二维码地址
# ---------------------------------------------------------------------------
def build_bind_url(raw_ticket: str, *, base_url: str | None = None) -> str:
    """把票据拼成扫码地址。

    优先使用显式 base_url / APP_BASE_URL；都没有时（例如本地 localhost）
    返回相对路径，由 UI 提示用户先配置 APP_BASE_URL。
    """
    base = (base_url or get_settings().app_base_url or "").strip().rstrip("/")
    path = "?" + urlencode({QUERY_PARAM: raw_ticket})
    if not base:
        return path
    return base + path


def is_reachable_by_phone(url: str) -> bool:
    """粗判：localhost / 127.0.0.1 之类的地址手机打不开。"""
    lowered = (url or "").lower()
    if not lowered.startswith("http"):
        return False
    return not any(
        marker in lowered for marker in ("localhost", "127.0.0.1", "0.0.0.0", "[::1]")
    )


def extract_ticket(raw: str | None) -> str | None:
    """从查询参数里取出并校验票据格式。"""
    value = (raw or "").strip()
    return value if looks_like_bind_ticket(value) else None


# ---------------------------------------------------------------------------
# 1. 电脑端：创建票据
# ---------------------------------------------------------------------------
def request_ticket(
    ctx: OwnerContext,
    *,
    base_url: str | None = None,
) -> TicketHandle:
    """已认证设备发起绑定请求，生成一次性票据。"""
    ensure_authenticated(ctx)
    if not ctx.device_id:
        raise AuthRequiredError("当前设备没有设备凭据，无法发起扫码绑定")

    settings = get_settings()
    if tickets.count_active(ctx.owner_id) >= settings.bind_ticket_active_limit:
        # 自动清理最旧的未使用票据，避免用户被自己卡住
        _cancel_oldest_active(ctx)
        if tickets.count_active(ctx.owner_id) >= settings.bind_ticket_active_limit:
            raise BindingError(MSG_EXHAUSTED)

    raw = generate_bind_ticket()
    row = tickets.create_ticket(
        ctx.owner_id,
        ctx.device_id,
        hash_token(raw),
        ttl_seconds=settings.bind_ticket_ttl_seconds,
    )
    handle = TicketHandle(
        ticket_id=row["id"],
        raw_ticket=raw,
        url=build_bind_url(raw, base_url=base_url),
        expires_at=row.get("expires_at"),
        ttl_seconds=settings.bind_ticket_ttl_seconds,
    )
    logger.info(
        "已生成扫码绑定票据：owner=%s device=%s ticket=%s",
        ctx.owner_id,
        ctx.device_id,
        handle.ticket_id,
    )
    return handle


def _cancel_oldest_active(ctx: OwnerContext) -> None:
    rows = [
        row
        for row in tickets.list_for_owner(ctx.owner_id, limit=20)
        if row.get("state") in tickets.ACTIVE_STATES
    ]
    if not rows:
        return
    oldest = sorted(rows, key=lambda r: str(r.get("created_at") or ""))[0]
    try:
        tickets.mark_cancelled(ctx.owner_id, oldest["id"])
    except Exception as exc:  # noqa: BLE001 - 清理失败不阻断主流程
        logger.warning("取消旧票据失败：%s", exc)


# ---------------------------------------------------------------------------
# 2. 电脑端：查询状态（轮询）
# ---------------------------------------------------------------------------
def status(ctx: OwnerContext, ticket_id: str) -> dict[str, Any] | None:
    """返回脱敏状态；票据不属于当前 Owner 时抛 PermissionDeniedError。"""
    ensure_authenticated(ctx)
    try:
        row = tickets.get_for_owner(ctx.owner_id, ticket_id)
    except ValidationError:
        return None
    if row is None:
        return None

    # 过期就把状态就地推进成 expired，UI 不必自己判断时间
    if row.get("state") in tickets.ACTIVE_STATES and _is_past(row.get("expires_at")):
        tickets.expire_stale(ctx.owner_id)
        row = tickets.get_for_owner(ctx.owner_id, ticket_id) or row

    view = tickets.public_ticket_view(row) or {}
    view["remaining_seconds"] = remaining_seconds(row.get("expires_at"))
    view["device_token_issued"] = row.get("state") == tickets.STATE_CONSUMED
    return view


# ---------------------------------------------------------------------------
# 3. 电脑端：批准 / 拒绝 / 取消
# ---------------------------------------------------------------------------
def approve(ctx: OwnerContext, ticket_id: str) -> dict[str, Any]:
    """批准手机的绑定申请（只能操作自己 Owner 的票据）。"""
    ensure_authenticated(ctx)
    row = _require_own_ticket(ctx, ticket_id)
    if row.get("state") == tickets.STATE_APPROVED:
        return tickets.public_ticket_view(row)  # 幂等
    if _is_past(row.get("expires_at")):
        tickets.expire_stale(ctx.owner_id)
        raise BindingError("二维码已过期，请重新生成。")

    updated = tickets.mark_approved(ctx.owner_id, ticket_id)
    if updated is None:
        raise BindingError("当前状态无法批准（可能手机尚未申请，或票据已失效）。")
    logger.info("已批准扫码绑定：owner=%s ticket=%s", ctx.owner_id, ticket_id)
    return tickets.public_ticket_view(updated)


def reject(ctx: OwnerContext, ticket_id: str) -> dict[str, Any] | None:
    """拒绝申请 / 撤回已批准但手机还没领取的票据。"""
    ensure_authenticated(ctx)
    _require_own_ticket(ctx, ticket_id)
    updated = tickets.mark_rejected(ctx.owner_id, ticket_id)
    if updated is None:
        raise BindingError("该申请已处理，无需再拒绝。")
    logger.info("已拒绝扫码绑定：owner=%s ticket=%s", ctx.owner_id, ticket_id)
    return tickets.public_ticket_view(updated)


def cancel(ctx: OwnerContext, ticket_id: str) -> dict[str, Any] | None:
    """作废票据（即使手机已经拿到链接也无法再绑定）。"""
    ensure_authenticated(ctx)
    _require_own_ticket(ctx, ticket_id)
    updated = tickets.mark_cancelled(ctx.owner_id, ticket_id)
    logger.info("已取消扫码绑定：owner=%s ticket=%s", ctx.owner_id, ticket_id)
    return tickets.public_ticket_view(updated)


def _require_own_ticket(ctx: OwnerContext, ticket_id: str) -> dict[str, Any]:
    row = tickets.get_for_owner(ctx.owner_id, ticket_id)
    if row is None:
        # 不区分「不存在」与「别人的」，避免枚举
        raise PermissionDeniedError("绑定请求不存在或无权访问")
    return row


# ---------------------------------------------------------------------------
# 4. 手机端：查看票据
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class TicketPreview:
    """手机端看到的脱敏信息（不含任何敏感数据）。"""

    ticket_id: str
    raw_ticket: str
    state: str
    expires_at: Any
    remaining_seconds: int
    owner_hint: str
    initiator_device_name: str | None
    requested_device_name: str | None

    @property
    def usable(self) -> bool:
        return self.state == tickets.STATE_PENDING and self.remaining_seconds > 0


def inspect_ticket(raw_ticket: str) -> TicketPreview:
    """手机扫码后打开页面时调用：校验存在 / 未过期 / 未被使用。"""
    raw = extract_ticket(raw_ticket)
    if raw is None:
        raise BindingError(MSG_INVALID)

    row = tickets.get_by_hash(hash_token(raw))
    if row is None:
        raise BindingError(MSG_INVALID)

    state = row.get("state")
    remaining = remaining_seconds(row.get("expires_at"))

    if state == tickets.STATE_CONSUMED:
        raise BindingError("这个绑定链接已经使用过了，请重新生成二维码。")
    if state in tickets.FINAL_STATES or remaining <= 0:
        raise BindingError(MSG_INVALID)

    owner = _owner_display(row.get("owner_id"))
    initiator = _device_display(row.get("initiator_device_id"), row.get("owner_id"))

    return TicketPreview(
        ticket_id=row["id"],
        raw_ticket=raw,
        state=state,
        expires_at=row.get("expires_at"),
        remaining_seconds=remaining,
        owner_hint=owner,
        initiator_device_name=initiator,
        requested_device_name=row.get("requested_device_name"),
    )


def _owner_display(owner_id: str | None) -> str:
    """只暴露脱敏后的 Owner 标识，不返回任何 Key/hash。"""
    value = str(owner_id or "")
    if len(value) <= 8:
        return "个人复习空间"
    return f"Owner {value[:8]}…"


def _device_display(device_id: Any, owner_id: Any) -> str | None:
    try:
        row = device_repository.get_device(str(device_id), str(owner_id))
    except Exception:  # noqa: BLE001
        return None
    return (row or {}).get("device_name")


# ---------------------------------------------------------------------------
# 5. 手机端：提交申请
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class RequestResult:
    """申请成功后返回给手机的会话凭证（只存 session_state）。"""

    ticket_id: str
    raw_ticket: str
    claim_secret: str
    state: str


def submit_request(
    raw_ticket: str,
    device_name: str,
    *,
    user_agent: str | None = None,
) -> RequestResult:
    """手机端申请绑定：状态 pending → requested，并返回 claim secret。"""
    raw = extract_ticket(raw_ticket)
    if raw is None:
        raise BindingError(MSG_INVALID)

    name = (device_name or "").strip()
    if not name:
        raise ValidationError("请填写这台设备的名称")
    if len(name) > device_repository.DEVICE_NAME_MAX:
        raise ValidationError(f"设备名称不能超过 {device_repository.DEVICE_NAME_MAX} 个字符")

    claim = generate_bind_claim()
    updated = tickets.mark_requested(
        hash_token(raw),
        claim_hash=hash_token(claim),
        device_name=name,
        user_agent=user_agent,
    )
    if updated is None:
        raise BindingError("这个绑定链接已被使用或已失效，请在电脑上重新生成二维码。")

    logger.info("收到扫码绑定申请：ticket=%s name=%r", updated.get("id"), name)
    return RequestResult(
        ticket_id=updated["id"],
        raw_ticket=raw,
        claim_secret=claim,
        state=updated.get("state") or tickets.STATE_REQUESTED,
    )


# ---------------------------------------------------------------------------
# 6. 手机端：轮询等待批准
# ---------------------------------------------------------------------------
def request_status(raw_ticket: str) -> dict[str, Any]:
    """手机端查询自己那张票的状态（只返回状态与时间，不返回 owner_id）。"""
    raw = extract_ticket(raw_ticket)
    if raw is None:
        raise BindingError(MSG_INVALID)
    row = tickets.get_by_hash(hash_token(raw))
    if row is None:
        raise BindingError(MSG_INVALID)

    state = row.get("state")
    remaining = remaining_seconds(row.get("expires_at"))
    if state in (tickets.STATE_PENDING, tickets.STATE_REQUESTED) and remaining <= 0:
        state = tickets.STATE_EXPIRED

    return {
        "state": state,
        "remaining_seconds": remaining,
        "device_name": row.get("requested_device_name"),
        "approved": state == tickets.STATE_APPROVED,
        "closed": state in tickets.FINAL_STATES or remaining <= 0,
    }


# ---------------------------------------------------------------------------
# 7. 手机端：领取新设备 Token
# ---------------------------------------------------------------------------
def claim(raw_ticket: str, claim_secret: str) -> BindResult:
    """用 claim secret 把「已批准」的票据换成独立的新设备 Token。"""
    raw = extract_ticket(raw_ticket)
    claim_value = (claim_secret or "").strip()
    if raw is None or not looks_like_bind_claim(claim_value):
        raise BindingError(MSG_INVALID)

    token = generate_device_token()
    result = tickets.claim_device(
        hash_token(raw),
        hash_token(claim_value),
        hash_token(token),
    )
    if result is None:
        raise BindingError(
            "还没有被批准，或这个链接已经使用/失效。请在电脑上确认并重新生成二维码。"
        )

    logger.info(
        "扫码绑定成功：owner=%s device=%s name=%r",
        result["owner_id"],
        result["device_id"],
        result["device_name"],
    )
    return BindResult(
        owner_id=result["owner_id"],
        device_id=result["device_id"],
        device_name=result["device_name"] or "扫码设备",
        device_token=token,
    )


# ---------------------------------------------------------------------------
# 8. 手机端：取消
# ---------------------------------------------------------------------------
def cancel_from_phone(raw_ticket: str) -> bool:
    raw = extract_ticket(raw_ticket)
    if raw is None:
        return False
    return tickets.cancel_by_hash(hash_token(raw))


# ---------------------------------------------------------------------------
# 9. 撤销设备时连带作废票据
# ---------------------------------------------------------------------------
def on_device_revoked(owner_id: str, device_id: str) -> int:
    """撤销设备后调用：作废它发起的未完成票据。"""
    try:
        return tickets.cancel_active_for_device(owner_id, device_id)
    except Exception as exc:  # noqa: BLE001 - 作废失败不应阻断撤销本身
        logger.warning("作废设备票据失败：%s", exc)
        return 0


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------
def _parse(value: Any) -> datetime | None:
    if value is None:
        return None
    try:
        parsed = value if isinstance(value, datetime) else datetime.fromisoformat(
            str(value).replace("Z", "+00:00")
        )
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def remaining_seconds(expires_at: Any, *, now: datetime | None = None) -> int:
    """距过期还剩多少秒（已过期返回 0）。"""
    parsed = _parse(expires_at)
    if parsed is None:
        return 0
    current = now or datetime.now(timezone.utc)
    delta = parsed - current
    return max(0, int(delta.total_seconds()))


def _is_past(value: Any) -> bool:
    return remaining_seconds(value) <= 0


def format_remaining(seconds: int) -> str:
    """把秒数格式化为 mm:ss。"""
    total = max(0, int(seconds))
    return f"{total // 60:02d}:{total % 60:02d}"


__all__ = [
    "BindingError",
    "MSG_EXHAUSTED",
    "MSG_INVALID",
    "QUERY_PARAM",
    "RequestResult",
    "TicketHandle",
    "TicketPreview",
    "approve",
    "build_bind_url",
    "cancel",
    "cancel_from_phone",
    "claim",
    "extract_ticket",
    "format_remaining",
    "inspect_ticket",
    "is_reachable_by_phone",
    "on_device_revoked",
    "reject",
    "remaining_seconds",
    "request_status",
    "request_ticket",
    "status",
    "submit_request",
]
