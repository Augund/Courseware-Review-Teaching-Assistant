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
