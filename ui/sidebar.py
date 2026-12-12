"""侧边栏：会话切换 / 历史记录 / 课件列表 / 设备管理 / 状态。

侧边栏只负责"选择"，不负责跑 Agent——所有耗时操作都放在主区域的
阶段面板里，避免用户点开设备管理时意外触发模型调用。
"""

from __future__ import annotations

import streamlit as st

from auth.models import OwnerContext
from services import chat_service, file_service
from ui.components import fmt_dt, truncate
from ui.device_management import render_device_management

_CONFIRM_DELETE_KEY = "_confirm_delete_session"


def render_sidebar(ctx: OwnerContext) -> str:
    """渲染侧边栏，返回当前选中的 session_id。"""
    with st.sidebar:
        st.markdown("## 🎓 AI 复习助教")
        st.caption(f"设备：{ctx.device_name or '未命名'} · Owner `{ctx.owner_id[:8]}…`")

        if st.button("➕ 新建复习会话", use_container_width=True, type="primary"):
            session = chat_service.create_session(ctx)
            st.session_state["session_id"] = session["id"]
            _clear_upload_signature()
            st.rerun()

        sessions = _safe_sessions(ctx)
        current_id = _resolve_current_session(sessions)

        st.markdown("### 🗂️ 历史会话")
        if not sessions:
            st.caption("还没有会话，点上面的按钮新建一个。")
        else:
            options = [s["id"] for s in sessions]
            index = options.index(current_id) if current_id in options else 0
            chosen = st.radio(
                "选择会话",
                options=options,
                index=index,
                format_func=lambda sid: _session_label(sessions, sid),
                key=f"session_picker_{len(options)}",
                label_visibility="collapsed",
            )
            if chosen and chosen != st.session_state.get("session_id"):
                st.session_state["session_id"] = chosen
                _clear_upload_signature()
                st.rerun()
            current_id = chosen or current_id

        _render_delete_control(ctx, sessions, current_id)

        st.divider()
        _render_courseware(ctx, current_id)

        st.divider()
        with st.expander("🔐 设备管理", expanded=False):
            render_device_management(ctx)

        st.divider()
        _render_system_status(ctx)

        return current_id


# ---------------------------------------------------------------------------
# 会话
# ---------------------------------------------------------------------------
def _safe_sessions(ctx: OwnerContext) -> list[dict]:
    try:
        return chat_service.list_sessions(ctx)
    except Exception as exc:  # noqa: BLE001
        st.error(f"读取会话失败：{exc}")
        return []


def _resolve_current_session(sessions: list[dict]) -> str:
    """确定当前会话：优先 session_state，其次最近一次。"""
    ids = [s["id"] for s in sessions]
    current = st.session_state.get("session_id")
    if current in ids:
        return current
    if ids:
        st.session_state["session_id"] = ids[0]
        return ids[0]
    st.session_state.pop("session_id", None)
    return ""


def _session_label(sessions: list[dict], session_id: str) -> str:
    for session in sessions:
        if session["id"] == session_id:
            return f"{truncate(session['title'], 24)} · {fmt_dt(session['updated_at'])}"
    return session_id


def _render_delete_control(ctx: OwnerContext, sessions: list[dict], current_id: str) -> None:
    if not sessions or not current_id:
        return

    with st.expander("🗑️ 删除会话", expanded=False):
        st.caption("删除后聊天记录会从列表隐藏（数据库保留，可人工恢复）。")

        if st.session_state.get(_CONFIRM_DELETE_KEY) == current_id:
            st.warning("确认删除当前会话？此操作不可在界面撤销。")
            col1, col2 = st.columns(2)
            if col1.button("确认删除", key="do_delete_session", type="primary", use_container_width=True):
                try:
                    chat_service.delete_session(ctx, current_id)
                except Exception as exc:  # noqa: BLE001
                    st.error(f"删除失败：{exc}")
                else:
                    st.session_state.pop(_CONFIRM_DELETE_KEY, None)
                    st.session_state.pop("session_id", None)
                    _clear_upload_signature()
                    st.success("已删除")
                    st.rerun()
            if col2.button("取消", key="cancel_delete_session", use_container_width=True):
                st.session_state.pop(_CONFIRM_DELETE_KEY, None)
                st.rerun()
        else:
            if st.button("删除当前会话", key="ask_delete_session", use_container_width=True):
                st.session_state[_CONFIRM_DELETE_KEY] = current_id
                st.rerun()


# ---------------------------------------------------------------------------
# 课件
# ---------------------------------------------------------------------------
def _render_courseware(ctx: OwnerContext, session_id: str) -> None:
    st.markdown("### 📎 已上传课件")
    try:
        files = file_service.list_courseware(ctx, session_id=session_id or None, limit=20)
    except Exception as exc:  # noqa: BLE001
        st.error(f"读取课件失败：{exc}")
        return

    if not files:
        st.caption("这个会话还没有课件。")
        return

    for row in files:
        size_kb = (row.get("file_size") or 0) / 1024
        with st.container(border=True):
            st.markdown(f"**{truncate(row['original_filename'], 30)}**")
            st.caption(
                f".{row.get('file_type')} · {size_kb:.0f} KB · {fmt_dt(row.get('created_at'))}"
            )
            has_text = bool((row.get("extracted_text") or "").strip())
            st.caption("已解析 ✅" if has_text else "未解析 ⚠️")


# ---------------------------------------------------------------------------
# 状态
# ---------------------------------------------------------------------------
def _render_system_status(ctx: OwnerContext) -> None:
    from agents.crewai_runtime import get_llm_config

    llm = get_llm_config()
    st.markdown("### ⚙️ 运行状态")
    if llm.is_ready:
        st.success(f"模型：`{llm.model}`", icon="✅")
    else:
        st.error(
            "未配置模型。请在 Streamlit Secrets 里设置 "
            "OPENAI_API_KEY / OPENAI_MODEL（可选 OPENAI_BASE_URL）。",
            icon="⚠️",
        )
    st.caption(f"设备 ID：`{(ctx.device_id or '—')[:8]}…`")


def _clear_upload_signature() -> None:
    st.session_state.pop("_last_upload_sig", None)


__all__ = ["render_sidebar"]
