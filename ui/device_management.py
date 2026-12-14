"""设备管理页面：查看 / 撤销设备、重新生成 Owner Key、解绑当前设备。

安全要点：
  * 所有操作都基于 OwnerContext（服务端从 Token 解析），不接受前端传 owner_id。
  * 撤销后该设备的 Token 立即失效；其他设备不受影响。
  * 新 Owner Key 只显示一次，旧 Key 立刻失效。
"""

from __future__ import annotations

import logging

import streamlit as st

from auth import device_auth
from auth.models import AuthError, OwnerContext
from auth.tokens import mask_secret

logger = logging.getLogger(__name__)

_CONFIRM_REVOKE = "_confirm_revoke_device"
_NEW_KEY = "_rotated_owner_key"
_ACTIVE_TICKET = "_active_bind_ticket"


def render_device_management(ctx: OwnerContext) -> None:
    """渲染设备管理面板。"""
    st.subheader("🖥️ 设备管理")

    col1, col2 = st.columns([3, 2])
    with col1:
        st.caption("Owner ID（内部标识，不能当凭证用）")
        st.code(ctx.owner_id, language=None)
    with col2:
        st.caption("当前设备")
        st.info(f"{ctx.device_name or '未命名'}")

    _render_rotated_key()

    _render_qr_binding(ctx)

    devices = _load_devices(ctx)
    if devices is None:
        return

    st.markdown("### 已绑定设备")
    for device in devices:
        _render_device_row(ctx, device)

    st.divider()
    _render_key_rotation(ctx)
    _render_unbind_current(ctx)


# ---------------------------------------------------------------------------
# 扫码绑定新设备
# ---------------------------------------------------------------------------
def _render_qr_binding(ctx: OwnerContext) -> None:
    """生成二维码 → 等待手机申请 → 批准/拒绝 → 显示结果。

    状态全部来自数据库，因此刷新页面、换标签页都不会丢。
    """
    from services import device_binding_service as binding
    from services import qr_service

    st.markdown("### 📱 扫码绑定新设备")
    st.caption(
        "用手机扫码打开绑定页，手机提交申请后**在这里批准**，"
        "手机即可获得自己的设备凭证并与本机共享同一 Owner 的数据。"
    )

    ticket = st.session_state.get(_ACTIVE_TICKET)
    if ticket:
        _render_active_ticket(ctx, binding, qr_service, ticket)
        return

    if st.button("生成二维码", key="start_qr_binding", use_container_width=True):
        try:
            handle = binding.request_ticket(ctx)
        except binding.BindingError as exc:
            st.error(str(exc))
            return
        except Exception as exc:  # noqa: BLE001
            logger.exception("生成扫码票据失败")
            st.error(f"生成失败：{exc}")
            return
        st.session_state[_ACTIVE_TICKET] = {
            "ticket_id": handle.ticket_id,
            "url": handle.url,
            "raw_ticket": handle.raw_ticket,
            "url_source": handle.url_source,
        }
        st.rerun()


def _render_active_ticket(ctx: OwnerContext, binding, qr_service, ticket: dict) -> None:
    """渲染「已生成二维码」的区域，并轮询状态。"""
    url = ticket.get("url") or ""
    source = ticket.get("url_source") or ""

    # 地址来源提示：自动推断成功时只做轻提示，不再报错
    if source == "detected-lan":
        st.caption("已自动使用本机局域网地址，请确保手机与电脑连在同一个 Wi-Fi。")
    elif source == "loopback-only":
        st.warning(
            "自动识别到的地址是 localhost，且没有探测到局域网 IP。\n\n"
            "请用 `http://<电脑局域网IP>:8501` 打开本站后再生成二维码，"
            "或直接把下面的链接发到手机上打开。"
        )
    elif source == "none":
        st.warning(
            "当前会话拿不到可访问的应用地址。\n\n"
            "请通过 `http(s)://` 地址访问本站（不要用本地文件或代理），"
            "或直接在手机浏览器打开下面的链接。"
        )

    # 用 code 块展示链接：避免 Markdown 把票据里的 _ / - 解析成格式
    st.caption("手机也可以直接打开这个链接：")
    st.code(url, language=None)

    if not binding.is_reachable_by_phone(url) and source not in ("loopback-only", "none"):
        st.warning("当前链接指向本机地址，手机无法访问。")

    qr = qr_service.render_qr(url)
    if qr.available:
        st.image(qr.png_bytes, caption="用手机相机扫描", width=220)
    else:
        st.info(f"无法生成二维码图片（{qr.reason}），请用上面的链接在手机打开。")
    st.caption("⚠️ 链接等同于一次性的绑定请求，请勿转发给他人；过期后自动失效。")

    try:
        from streamlit import fragment
    except Exception:  # noqa: BLE001
        fragment = None

    if fragment is not None:
        panel = fragment(run_every=2)(_render_ticket_status)
    else:
        panel = _render_ticket_status
    panel(ctx, binding, ticket)


def _render_ticket_status(ctx: OwnerContext, binding, ticket: dict) -> None:
    """轮询票据状态并渲染对应按钮（电脑端）。"""
    ticket_id = ticket.get("ticket_id") or ""
    try:
        view = binding.status(ctx, ticket_id)
    except Exception as exc:  # noqa: BLE001
        st.warning(f"暂时无法获取绑定状态：{exc}")
        return

    if view is None:
        st.error("绑定请求已丢失，请重新生成二维码。")
        _clear_active_ticket()
        return

    state = view.get("state")
    remaining = binding.format_remaining(view.get("remaining_seconds") or 0)

    if state == "pending":
        st.info(f"⏳ 等待手机扫码…（剩余 {remaining}）")
        _render_cancel_ticket(ctx)
        return

    if state == "requested":
        st.warning("📲 有新设备请求绑定，请确认是否是你本人操作：")
        with st.container(border=True):
            st.markdown(f"**设备名称：** {view.get('device_name') or '（未命名）'}")
            ua = view.get("user_agent") or ""
            if ua:
                st.caption(f"User-Agent：{ua[:120]}")
            st.caption(f"链接剩余有效时间：{remaining}")

        col1, col2 = st.columns(2)
        if col1.button("✅ 批准", key="approve_bind", type="primary", use_container_width=True):
            _approve(ctx, binding, ticket_id)
        if col2.button("❌ 拒绝", key="reject_bind", use_container_width=True):
            _reject(ctx, binding, ticket_id)
        return

    if state == "approved":
        st.success(f"✅ 已批准，等待手机领取设备凭证…（剩余 {remaining}）")
        with st.container(border=True):
            st.markdown(f"**设备名称：** {view.get('device_name') or '（未命名）'}")
        col1, col2 = st.columns(2)
        if col1.button("撤销这次批准", key="revert_approve", use_container_width=True):
            _reject(ctx, binding, ticket_id)
        if col2.button("结束", key="close_ticket", use_container_width=True):
            _clear_active_ticket()
            st.rerun()
        return

    if state == "consumed":
        st.success(
            f"🎉 绑定成功：{view.get('device_name') or '新设备'} 已加入。"
            "它拥有独立的设备凭证，可在下方设备列表里随时撤销。"
        )
        if st.button("完成", key="finish_bind", type="primary", use_container_width=True):
            _clear_active_ticket()
            st.rerun()
        return

    if state == "expired":
        st.error("二维码已过期，请重新生成。")
    elif state == "cancelled":
        st.warning("这次绑定已被取消或拒绝。")
    else:
        st.warning(f"未知状态：{state}")

    if st.button("重新生成二维码", key="regen_bind"):
        _clear_active_ticket()
        st.rerun()


def _render_cancel_ticket(ctx: OwnerContext) -> None:
    if st.button("取消这次绑定", key="cancel_ticket", use_container_width=True):
        _cancel(ctx)


def _approve(ctx: OwnerContext, binding, ticket_id: str) -> None:
    try:
        binding.approve(ctx, ticket_id)
    except Exception as exc:  # noqa: BLE001
        st.error(f"批准失败：{exc}")
        return
    st.rerun()


def _reject(ctx: OwnerContext, binding, ticket_id: str) -> None:
    try:
        binding.reject(ctx, ticket_id)
    except Exception as exc:  # noqa: BLE001
        st.error(f"操作失败：{exc}")
        return
    st.rerun()


def _cancel(ctx: OwnerContext) -> None:
    from services import device_binding_service as binding

    ticket = st.session_state.get(_ACTIVE_TICKET) or {}
    try:
        if ticket.get("ticket_id"):
            binding.cancel(ctx, ticket["ticket_id"])
    except Exception as exc:  # noqa: BLE001
        st.warning(f"取消失败：{exc}")
    _clear_active_ticket()
    st.rerun()


def _clear_active_ticket() -> None:
    st.session_state.pop(_ACTIVE_TICKET, None)


# ---------------------------------------------------------------------------
# 设备列表
# ---------------------------------------------------------------------------
def _load_devices(ctx: OwnerContext) -> list[dict] | None:
    try:
        return device_auth.get_bound_devices(ctx)
    except AuthError as exc:
        st.error(str(exc))
        return None
    except Exception as exc:  # noqa: BLE001
        logger.exception("读取设备列表失败")
        st.error(f"读取设备列表失败：{exc}")
        return None


def _render_device_row(ctx: OwnerContext, device: dict) -> None:
    is_current = device["id"] == ctx.device_id
    active = device["is_active"]

    label = device["device_name"] or "未命名设备"
    if is_current:
        label += "（当前设备）"
    if not active:
        label += " · 已撤销"

    with st.container(border=True):
        left, right = st.columns([4, 1])
        with left:
            st.markdown(f"**{label}**")
            st.caption(
                f"绑定于 {_fmt(device.get('created_at'))} · "
                f"最近访问 {_fmt(device.get('last_seen_at'))}"
            )
            ua = device.get("user_agent")
            if ua:
                st.caption(f"UA: {ua[:120]}")

        with right:
            if not active:
                st.caption("—")
                return

            if st.session_state.get(_CONFIRM_REVOKE) == device["id"]:
                st.warning("确认撤销？")
                if st.button("确认", key=f"confirm_{device['id']}", type="primary"):
                    _do_revoke(ctx, device)
                if st.button("取消", key=f"cancel_{device['id']}"):
                    st.session_state.pop(_CONFIRM_REVOKE, None)
                    st.rerun()
            else:
                if st.button("撤销", key=f"revoke_{device['id']}"):
                    st.session_state[_CONFIRM_REVOKE] = device["id"]
                    st.rerun()


def _do_revoke(ctx: OwnerContext, device: dict) -> None:
    try:
        device_auth.revoke_device(ctx, device["id"])
    except AuthError as exc:
        st.error(str(exc))
        return
    except Exception as exc:  # noqa: BLE001
        logger.exception("撤销设备失败")
        st.error(f"撤销失败：{exc}")
        return

    st.session_state.pop(_CONFIRM_REVOKE, None)
    st.success(f"已撤销「{device['device_name']}」，该设备将立即失去访问权限。")

    if device["id"] == ctx.device_id:
        # 撤销的是当前设备：清掉本地凭证并重新加载，回到绑定页
        st.info("你撤销了当前设备，正在退出……")
        _clear_and_reload()


# ---------------------------------------------------------------------------
# Owner Key 轮换
# ---------------------------------------------------------------------------
def _render_key_rotation(ctx: OwnerContext) -> None:
    st.markdown("### Owner Key")
    st.caption(
        "Key 只在绑定新设备时使用。重新生成后旧 Key 立即失效，"
        "已绑定的设备不受影响。"
    )

    with st.expander("重新生成 Owner Key", expanded=False):
        st.warning(
            "生成新 Key 后，任何还在使用旧 Key 的设备将无法再绑定。"
            "请把新 Key 保存到密码管理器。"
        )
        confirm = st.checkbox("我明白旧 Key 会立即失效", key="confirm_rotate")
        if st.button("生成新 Owner Key", disabled=not confirm):
            try:
                new_key = device_auth.regenerate_owner_key(ctx)
            except AuthError as exc:
                st.error(str(exc))
                return
            except Exception as exc:  # noqa: BLE001
                logger.exception("轮换 Owner Key 失败")
                st.error(f"生成失败：{exc}")
                return
            st.session_state[_NEW_KEY] = new_key
            st.rerun()


def _render_rotated_key() -> None:
    key = st.session_state.pop(_NEW_KEY, None)
    if not key:
        return
    st.success("新的 Owner Key 已生成（只显示这一次）：")
    st.code(key, language=None)
    st.caption(f"指纹：{mask_secret(key)}")
    st.warning("请立刻保存。关闭页面后无法再次查看。")


# ---------------------------------------------------------------------------
# 解绑当前设备
# ---------------------------------------------------------------------------
def _render_unbind_current(ctx: OwnerContext) -> None:
    with st.expander("解绑这台设备", expanded=False):
        st.caption(
            "解绑后这台设备需要重新输入 Owner Key 才能访问。"
            "手机、电脑上的其他设备不受影响。"
        )
        if st.button("解绑并退出", key="unbind_current"):
            try:
                device_auth.unbind_current_device(ctx)
            except AuthError as exc:
                st.error(str(exc))
                return
            except Exception as exc:  # noqa: BLE001
                logger.exception("解绑当前设备失败")
                st.error(f"解绑失败：{exc}")
                return
            _clear_and_reload()


def _clear_and_reload() -> None:
    for key in ("_pending_device_token", "_confirm_revoke_device"):
        st.session_state.pop(key, None)
    st.rerun()


def _fmt(value: object) -> str:
    """把 ISO 时间压缩成可读形式。"""
    if not value:
        return "—"
    text = str(value).replace("T", " ").replace("+00:00", " UTC")
    return text[:19] + (" UTC" if "UTC" in text else "")


__all__ = ["render_device_management"]
