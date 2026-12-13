"""设备绑定页面。

对外只暴露一个入口：render_binding_gate()
  * 已绑定 → 返回 OwnerContext
  * 未绑定 → 渲染绑定界面并返回 None（调用方应 st.stop()）

四种状态：
  0. 网址带扫码票据（?bind_ticket=bt_...）→ 手机扫码绑定页（优先）
  1. 系统还没有 Owner      → 显示初始化面板（可选口令保护）
  2. 有 Owner 但没有设备   → 显示 Owner Key + 设备名绑定表单
  3. 已绑定                → 直接放行
"""

from __future__ import annotations

import logging

import streamlit as st

from auth import cookie_manager, device_auth, owner_manager
from auth.models import AuthError
from auth.models import OwnerContext
from config.settings import get_settings

logger = logging.getLogger(__name__)

PENDING_TOKEN_KEY = "_pending_device_token"
NEW_OWNER_KEY = "_new_owner_key"


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------
def render_binding_gate() -> OwnerContext | None:
    """返回已认证上下文；未认证时渲染绑定界面并返回 None。"""
    ctx = device_auth.get_current_owner()
    if ctx is not None:
        _clear_scan_query()
        return ctx

    # 手机扫码打开的链接：优先渲染扫码绑定页，不显示 Owner Key 表单
    if _render_scan_entry():
        return None

    error = device_auth.pop_auth_error()
    if error:
        st.warning(error)

    owner = owner_manager.get_single_owner()
    if owner is None or not owner_manager.has_owner_key(owner):
        _render_initialization()
    else:
        _render_bind_form()

    _render_pending_token_fallback()
    return None


def _render_scan_entry() -> bool:
    """如果 URL 里带扫码票据，渲染手机绑定页并返回 True。"""
    from services.device_binding_service import QUERY_PARAM, extract_ticket, is_reachable_by_phone

    raw = None
    try:
        raw = st.query_params.get(QUERY_PARAM)
        if isinstance(raw, list):
            raw = raw[0] if raw else None
    except Exception:  # noqa: BLE001 - 非 Streamlit 运行期
        return False

    if not raw:
        return False

    if extract_ticket(str(raw)) is None:
        st.error("绑定链接格式不正确，请在电脑上重新生成二维码。")
        _clear_scan_query()
        return True

    from ui.device_qr_binding import render_scan_page

    render_scan_page(str(raw))
    return True


def _clear_scan_query() -> None:
    """绑定完成后把票据从地址栏移除，避免泄露到浏览记录/Referer。"""
    from services.device_binding_service import QUERY_PARAM

    try:
        if QUERY_PARAM in st.query_params:
            del st.query_params[QUERY_PARAM]
    except Exception:  # noqa: BLE001
        pass


# ---------------------------------------------------------------------------
# 状态 1：首次初始化
# ---------------------------------------------------------------------------
def _render_initialization() -> None:
    st.subheader("👋 首次使用：初始化个人 Owner")
    st.markdown(
        "系统会为你生成一个**只属于你**的 Owner ID 和一枚 **Owner Key**。\n\n"
        "- Owner ID 是内部标识，不能用来登录。\n"
        "- Owner Key 只在**第一次绑定新设备**时需要输入。\n"
        "- Key 只显示一次，请立刻保存到密码管理器。"
    )

    settings = get_settings()
    bootstrap_input = ""
    if settings.auth_bootstrap_key:
        st.info("已启用初始化口令保护：创建 Owner 需要输入 AUTH_BOOTSTRAP_KEY。")
        bootstrap_input = st.text_input("初始化口令", type="password")

    if st.button("创建我的 Owner", type="primary", use_container_width=True):
        try:
            result = owner_manager.bootstrap_owner(bootstrap_input or None)
        except AuthError as exc:
            st.error(str(exc))
            return
        except Exception as exc:  # noqa: BLE001
            st.error(f"初始化失败：{exc}")
            return

        if result is None:
            st.info("Owner 已存在，请直接输入 Owner Key 绑定设备。")
            st.rerun()

        st.session_state[NEW_OWNER_KEY] = result["owner_key"]
        st.rerun()

    _render_new_owner_key()


def _render_new_owner_key() -> None:
    key = st.session_state.get(NEW_OWNER_KEY)
    if not key:
        return

    st.success("Owner 创建成功！下面是你的 Owner Key（只显示这一次）：")
    st.code(key, language=None)
    st.warning(
        "⚠️ 请立刻复制保存。关闭页面后将无法再次查看；"
        "如果丢失，只能通过已绑定的设备重新生成。"
    )


# ---------------------------------------------------------------------------
# 状态 2：绑定设备
# ---------------------------------------------------------------------------
def _render_bind_form() -> None:
    st.subheader("🔗 绑定这台设备")

    new_key = st.session_state.get(NEW_OWNER_KEY)
    if new_key:
        st.caption("已自动填入刚生成的 Owner Key，填写设备名即可完成绑定。")

    with st.form("bind_device_form"):
        owner_key = st.text_input(
            "Owner Key",
            value=new_key or "",
            type="password",
            placeholder="ok_...",
            help="在任意一台已绑定设备上生成，只用于绑定新设备。",
        )
        device_name = st.text_input(
            "设备名称",
            value=_guess_device_name(),
            max_chars=100,
            help="例如 My Laptop / My Phone，方便日后在设备管理里区分。",
        )
        submitted = st.form_submit_button("绑定", type="primary", use_container_width=True)

    if not submitted:
        return

    try:
        result = device_auth.bind_device(
            owner_key,
            device_name,
            user_agent=_user_agent(),
        )
    except AuthError as exc:
        st.error(str(exc))
        return
    except Exception as exc:  # noqa: BLE001
        logger.exception("绑定设备失败")
        st.error(f"绑定失败：{exc}")
        return

    # 只在服务端 session_state 暂存，用于 Cookie 失败时的兜底
    st.session_state[PENDING_TOKEN_KEY] = result.device_token
    mode = cookie_manager.persist_token(result.device_token)
    st.session_state.pop(NEW_OWNER_KEY, None)

    st.success(f"绑定成功：{result.device_name}（凭证方式：{mode}）")
    st.rerun()


# ---------------------------------------------------------------------------
# 兜底：Cookie 未被接受
# ---------------------------------------------------------------------------
def _render_pending_token_fallback() -> None:
    token = st.session_state.get(PENDING_TOKEN_KEY)
    if not token:
        return

    st.divider()
    st.warning(
        "已绑定，但浏览器似乎没有接受 Cookie（隐私模式或 iframe 限制）。\n"
        "可以改用「链接模式」：设备凭证会放在 URL 参数里，刷新仍有效，"
        "但会出现在浏览器历史中，安全性低于 Cookie。"
    )
    col1, col2 = st.columns(2)
    if col1.button("改用链接模式", use_container_width=True):
        cookie_manager.persist_token(token, mode=cookie_manager.MODE_BOTH)
        st.rerun()
    if col2.button("重新尝试 Cookie", use_container_width=True):
        cookie_manager.persist_token(token, mode=cookie_manager.MODE_COOKIE)
        st.rerun()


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
    if not ua:
        return "我的设备"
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


__all__ = ["render_binding_gate", "NEW_OWNER_KEY", "PENDING_TOKEN_KEY"]
