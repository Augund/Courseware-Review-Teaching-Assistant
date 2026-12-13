"""手机端扫码绑定页（由 `?bind_ticket=bt_...` 进入）。

为什么不用 `st.session_state` 做跨设备状态：
  电脑和手机是两个完全独立的 Streamlit 会话，内存状态互不可见。
  因此**所有状态都存在 Supabase 的 `device_bind_tickets` 表里**，
  两端只是各自轮询读取（`st.fragment(run_every=...)`）。
  `st.session_state` 只保存「手机自己那张票 + claim secret」这类会话私密数据，
  不承担任何共享状态。

手机侧的安全边界：
  * 页面只显示脱敏的 Owner 提示（Owner 前 8 位）与发起设备名；
  * 扫码本身**不能**完成绑定，必须电脑端批准；
  * 领取 Token 需要本会话里的 claim secret（刷新丢失则失败关闭，不会误绑）。
"""

from __future__ import annotations

import logging

import streamlit as st

from auth import cookie_manager
from auth.models import AuthError
from services import device_binding_service as binding
from services.device_binding_service import (
    BindingError,
    TicketPreview,
    format_remaining,
)

logger = logging.getLogger(__name__)

#: 手机会话里记住「我扫的是哪张票」以及 claim secret（只在本浏览器会话内）
CLAIM_KEY = "_qr_claim"
TOKEN_KEY = "_qr_device_token"
POLL_SECONDS = 2


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------
def render_scan_page(raw_ticket: str) -> None:
    """渲染手机端绑定流程。"""
    st.markdown("## 📱 扫码绑定新设备")

    state = st.session_state.get(CLAIM_KEY) or {}
    same_ticket = state.get("raw_ticket") == raw_ticket

    try:
        preview = binding.inspect_ticket(raw_ticket)
    except BindingError as exc:
        st.error(str(exc))
        st.caption("回到电脑上重新点击「扫码绑定新设备」即可生成新的二维码。")
        _render_manual_fallback()
        return

    if not same_ticket:
        _render_confirm_form(preview)
        return

    # 本会话已经提交过申请：进入等待 / 领取阶段
    _render_waiting(raw_ticket, preview, claim_secret=state.get("claim_secret") or "")


# ---------------------------------------------------------------------------
# 第 1 步：确认
# ---------------------------------------------------------------------------
def _render_confirm_form(preview: TicketPreview) -> None:
    with st.container(border=True):
        st.markdown(f"**即将绑定到：** {preview.owner_hint}")
        if preview.initiator_device_name:
            st.caption(f"发起设备：{preview.initiator_device_name}")
        st.caption(f"链接有效期：{format_remaining(preview.remaining_seconds)}")

    st.info(
        "为确认这是你本人的操作，绑定需要**在电脑上批准**。\n\n"
        "点击下方按钮后，请回到电脑查看申请并点「批准」。"
    )

    if not preview.usable:
        st.warning("这个绑定链接已被使用或已失效，请在电脑上重新生成二维码。")
        return

    with st.form("qr_bind_confirm"):
        device_name = st.text_input(
            "这台设备的名称",
            value=_guess_device_name(),
            max_chars=100,
            help="例如 My Phone，方便以后在设备管理里识别。",
        )
        submitted = st.form_submit_button(
            "✅ 确认绑定这台设备", type="primary", use_container_width=True
        )

    if not submitted:
        return

    try:
        result = binding.submit_request(
            preview.raw_ticket, device_name, user_agent=_user_agent()
        )
    except BindingError as exc:
        st.error(str(exc))
        return
    except Exception as exc:  # noqa: BLE001
        logger.exception("提交绑定申请失败")
        st.error(f"提交失败：{exc}")
        return

    # claim secret 只存在于本浏览器会话；刷新丢失时失败关闭
    st.session_state[CLAIM_KEY] = {
        "raw_ticket": result.raw_ticket,
        "claim_secret": result.claim_secret,
        "ticket_id": result.ticket_id,
    }
    st.rerun()


# ---------------------------------------------------------------------------
# 第 2 步：等待电脑批准 → 领取 Token
# ---------------------------------------------------------------------------
def _render_waiting(raw_ticket: str, preview: TicketPreview, *, claim_secret: str) -> None:
    with st.container(border=True):
        st.markdown(f"**绑定的 Owner：** {preview.owner_hint or '（已确认）'}")
        if preview.requested_device_name:
            st.caption(f"本机将登记为：{preview.requested_device_name}")

    if not claim_secret:
        st.warning(
            "这台手机的申请凭证已丢失（可能因为刷新页面或换了浏览器）。\n\n"
            "请在电脑上取消本次绑定，然后重新扫码。"
        )
        _render_cancel_button(raw_ticket)
        return

    # 轮询：只在「等待中」时刷新，避免白耗请求
    _poll_status(raw_ticket)


def _poll_status(raw_ticket: str) -> None:
    """每 2 秒读取一次票据状态（状态全部来自数据库）。"""
    try:
        from streamlit import fragment
    except Exception:  # noqa: BLE001 - 老版本 Streamlit 没有 fragment
        fragment = None

    if fragment is not None:
        poller = fragment(run_every=POLL_SECONDS)(_render_status_once)
    else:
        poller = _render_status_once
    poller(raw_ticket)


def _render_status_once(raw_ticket: str) -> None:
    try:
        status = binding.request_status(raw_ticket)
    except BindingError as exc:
        st.error(str(exc))
        return
    except Exception as exc:  # noqa: BLE001
        st.warning(f"暂时无法获取状态，稍后会自动重试。（{exc}）")
        return

    state = status.get("state")
    remaining = format_remaining(status.get("remaining_seconds") or 0)

    if state in ("pending", "requested"):
        st.info(f"⏳ 等待电脑批准…（链接剩余 {remaining}）")
        st.caption("请回到电脑的「设备管理 → 扫码绑定新设备」里点「批准」。")
        _render_cancel_button(raw_ticket)
        return

    if state == "approved":
        _claim_and_finish(raw_ticket)
        return

    if state == "consumed":
        st.error("这个绑定链接已经被使用过了。如果手机没有自动登录，请重新扫码。")
        _reset()
        return

    if state == "expired":
        st.error("二维码已过期，请在电脑上重新生成。")
        _reset()
        return

    st.error("这次绑定已被取消或被拒绝。")
    _reset()


def _claim_and_finish(raw_ticket: str) -> None:
    """电脑已批准：一次性领取新设备 Token 并写入 Cookie。"""
    state = st.session_state.get(CLAIM_KEY) or {}
    claim_secret = state.get("claim_secret") or ""
    existing = st.session_state.get(TOKEN_KEY)

    if not existing:
        try:
            result = binding.claim(raw_ticket, claim_secret)
        except BindingError as exc:
            st.error(str(exc))
            _render_cancel_button(raw_ticket)
            return
        except Exception as exc:  # noqa: BLE001
            logger.exception("领取设备凭证失败")
            st.error(f"领取设备凭证失败：{exc}")
            return
        existing = result.device_token
        st.session_state[TOKEN_KEY] = existing
        mode = cookie_manager.persist_token(existing)
        logger.info("扫码绑定完成：device=%s 凭证方式=%s", result.device_id, mode)

    _cleanup_query()
    st.success("✅ 绑定成功！正在进入聊天页…")
    st.session_state.pop(CLAIM_KEY, None)
    st.session_state.pop(TOKEN_KEY, None)
    for key in ("_pending_device_token",):
        st.session_state.pop(key, None)

    # 让下一次脚本运行重新解析身份（此时浏览器已带上新 Token）
    rerun = getattr(st, "rerun", None)
    if callable(rerun):
        try:
            rerun(scope="app")
        except TypeError:
            rerun()


# ---------------------------------------------------------------------------
# 取消与兜底
# ---------------------------------------------------------------------------
def _render_cancel_button(raw_ticket: str) -> None:
    if st.button("取消这次绑定", key="qr_cancel", use_container_width=True):
        try:
            binding.cancel_from_phone(raw_ticket)
        except Exception as exc:  # noqa: BLE001
            st.warning(f"取消失败：{exc}")
        _reset()
        st.info("已取消。电脑上的二维码也随之失效，需要重新生成。")


def _render_manual_fallback() -> None:
    """扫码页失效时，告诉用户还有哪条路可走。"""
    st.caption("也可以回到本机，在绑定页输入 Owner Key 手动绑定。")


def _reset() -> None:
    st.session_state.pop(CLAIM_KEY, None)
    st.session_state.pop(TOKEN_KEY, None)
    _cleanup_query()


def _cleanup_query() -> None:
    try:
        from services.device_binding_service import QUERY_PARAM

        if QUERY_PARAM in st.query_params:
            del st.query_params[QUERY_PARAM]
    except Exception:  # noqa: BLE001
        pass


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------
def _user_agent() -> str | None:
    try:
        return st.context.headers.get("User-Agent")
    except Exception:  # noqa: BLE001
        return None


def _guess_device_name() -> str:
    ua = (_user_agent() or "").lower()
    if "iphone" in ua:
        return "iPhone"
    if "ipad" in ua:
        return "iPad"
    if "android" in ua:
        return "Android 手机"
    if "windows" in ua:
        return "Windows 电脑"
    if "macintosh" in ua or "mac os" in ua:
        return "Mac"
    if "linux" in ua:
        return "Linux 设备"
    return "我的设备"


__all__ = ["CLAIM_KEY", "TOKEN_KEY", "render_scan_page"]
