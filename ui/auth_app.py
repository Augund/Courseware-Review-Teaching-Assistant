"""第二阶段验收用 Streamlit 入口（不含聊天主界面）。

运行：
    streamlit run ui/auth_app.py

用途：在电脑和手机上真实验证
  1. 首次初始化 / 用 Owner Key 绑定设备
  2. 两台设备得到同一个 Owner ID
  3. 跨设备读取会话、写入消息
  4. 设备撤销后立即失效
  5. 刷新后身份保持

注意：本文件只是本阶段的独立验证台，不是最终聊天界面（第四阶段实现）。
"""

from __future__ import annotations

import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import streamlit as st

from auth import cookie_manager, device_auth
from auth.guards import require_session
from auth.models import AuthError, PermissionDeniedError
from database import chat_repository
from ui.device_binding import render_binding_gate
from ui.device_management import render_device_management

st.set_page_config(page_title="身份与设备 · 验收", page_icon="🔐", layout="centered")

ctx = render_binding_gate()
if ctx is None:
    st.stop()

st.title("🔐 身份与设备（第二阶段验收）")
st.success(
    f"已认证 · 设备：{ctx.device_name} · Owner：`{ctx.owner_id[:8]}…`"
)

tab_devices, tab_shared, tab_diag = st.tabs(["设备管理", "跨设备数据", "诊断"])

# ---------------------------------------------------------------------------
# Tab 1：设备管理
# ---------------------------------------------------------------------------
with tab_devices:
    render_device_management(ctx)

# ---------------------------------------------------------------------------
# Tab 2：跨设备数据（验证手机/电脑共享同一个 owner_id）
# ---------------------------------------------------------------------------
with tab_shared:
    st.caption(
        "在电脑上创建会话，到手机上刷新本页应能看到同一条；"
        "反之亦然。"
    )

    if st.button("创建一个测试会话", type="primary"):
        try:
            session = chat_repository.create_session(
                ctx.owner_id, title=f"验收会话 · {ctx.device_name}"
            )
            st.success(f"已创建会话 {session['id'][:8]}…")
        except Exception as exc:  # noqa: BLE001
            st.error(f"创建失败：{exc}")

    try:
        sessions = chat_repository.get_sessions(ctx.owner_id, limit=20)
    except Exception as exc:  # noqa: BLE001
        st.error(f"读取会话失败：{exc}")
        sessions = []

    st.markdown(f"当前 Owner 共有 **{len(sessions)}** 个会话")
    if not sessions:
        st.info("还没有会话，点上面的按钮创建一个。")

    for session in sessions:
        with st.container(border=True):
            st.markdown(f"**{session['title']}**")
            st.caption(
                f"id={session['id'][:8]}… · 阶段={session['current_stage']} · "
                f"更新于 {str(session['updated_at'])[:19]}"
            )

            messages = chat_repository.get_messages(session["id"], ctx.owner_id, limit=50)
            st.caption(f"消息 {len(messages)} 条")
            for message in messages[-3:]:
                st.text(f"{message['role']}: {message['content'][:80]}")

            # 用 guards 走一遍归属校验，顺便验证越权会被拒
            try:
                require_session(session["id"], ctx)
            except PermissionDeniedError:
                st.error("归属校验失败（不应发生）")

            new_message = st.text_input(
                "追加一条消息", key=f"msg_{session['id']}", placeholder="输入后回车下方按钮"
            )
            if st.button("写入消息", key=f"send_{session['id']}") and new_message.strip():
                chat_repository.save_message(
                    ctx.owner_id, session["id"], "user", new_message.strip()
                )
                st.rerun()

# ---------------------------------------------------------------------------
# Tab 3：诊断
# ---------------------------------------------------------------------------
with tab_diag:
    st.markdown("### 浏览器凭证")
    st.json(cookie_manager.diagnose())

    st.markdown("### 身份")
    st.write(
        {
            "owner_id": ctx.owner_id,
            "device_id": ctx.device_id,
            "device_name": ctx.device_name,
            "authenticated": ctx.authenticated,
        }
    )

    st.markdown("### 刷新恢复测试")
    st.caption("按 F5 刷新本页，如果仍停留在此页面，说明凭证持久化有效。")

    if st.button("解绑并退出（危险）"):
        try:
            device_auth.unbind_current_device(ctx)
        except AuthError as exc:
            st.error(str(exc))
        else:
            st.rerun()
