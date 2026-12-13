"""侧边栏：会话切换 / 历史记录 / 课件列表 + 存储空间 / 设备管理 / 状态。

侧边栏只负责"选择"，不负责跑 Agent——所有耗时操作都放在主区域的
阶段面板里，避免用户点开设备管理时意外触发模型调用。
"""

from __future__ import annotations

import streamlit as st

from auth.models import OwnerContext
from services import chat_service, file_service
from services.storage_quota_service import format_bytes
from ui.components import fmt_dt, truncate
from ui.device_management import render_device_management

_CONFIRM_DELETE_KEY = "_confirm_delete_session"
_CONFIRM_DELETE_FILE_KEY = "_confirm_delete_file"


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
# 课件 + 存储空间
# ---------------------------------------------------------------------------
def _render_courseware(ctx: OwnerContext, session_id: str) -> None:
    st.markdown("### 📎 已上传课件")
    summary = _safe_summary(ctx)
    _render_storage_panel(summary)

    try:
        files = file_service.list_courseware(ctx, session_id=session_id or None, limit=20)
    except Exception as exc:  # noqa: BLE001
        st.error(f"读取课件失败：{exc}")
        return

    if not files:
        st.caption("这个会话还没有课件。")
        return

    for row in files:
        _render_courseware_item(ctx, row)


def _render_storage_panel(summary: dict | None) -> None:
    """项目总容量 / 已用 / 剩余 / 课件数 / 单文件上限。"""
    with st.container(border=True):
        if summary is None:
            st.caption("⚠️ 存储空间统计不可用（请检查 0004 迁移是否已执行）。")
            return

        st.markdown("#### 💾 存储空间")
        st.progress(
            min(max(summary.get("percent", 0.0) / 100, 0.0), 1.0),
            text=f"已用 {summary['used_label']} / {summary['total_label']}"
            f"（{summary.get('percent', 0):g}%）",
        )

        col1, col2 = st.columns(2)
        col1.metric("已使用", summary["used_label"])
        col2.metric("剩余空间", summary["remaining_label"])

        col3, col4 = st.columns(2)
        count = summary.get("courseware_count")
        col3.metric("课件数量", "—" if count is None else f"{count} 个")
        col4.metric("单文件上限", summary["max_upload_label"])

        if summary.get("reserved_bytes"):
            st.caption(f"其中 {summary['reserved_label']} 正在被其它上传占用（临时预留）。")
        st.caption(
            "总容量为本应用设置的额度（STORAGE_TOTAL_MB）；"
            "已用空间来自 Supabase Storage 实际对象统计。"
        )


def _render_courseware_item(ctx: OwnerContext, row: dict) -> None:
    file_id = row["id"]
    size_label = _format_size(row.get("file_size"))
    with st.container(border=True):
        st.markdown(f"**{truncate(row['original_filename'], 30)}**")
        st.caption(
            f".{row.get('file_type')} · {size_label} · {fmt_dt(row.get('created_at'))}"
        )
        has_text = bool((row.get("extracted_text") or "").strip())
        st.caption("已解析 ✅" if has_text else "未解析 ⚠️")

        if st.session_state.get(_CONFIRM_DELETE_FILE_KEY) == file_id:
            st.warning("删除后不可恢复，且会释放占用空间。")
            col1, col2 = st.columns(2)
            if col1.button("确认删除", key=f"do_del_file_{file_id}", type="primary"):
                _delete_file(ctx, file_id, row.get("original_filename"))
            if col2.button("取消", key=f"cancel_del_file_{file_id}"):
                st.session_state.pop(_CONFIRM_DELETE_FILE_KEY, None)
                st.rerun()
        else:
            if st.button("🗑️ 删除", key=f"ask_del_file_{file_id}"):
                st.session_state[_CONFIRM_DELETE_FILE_KEY] = file_id
                st.rerun()


def _delete_file(ctx: OwnerContext, file_id: str, filename: str | None) -> None:
    try:
        file_service.delete_courseware(ctx, file_id)
    except Exception as exc:  # noqa: BLE001 - 明确失败原因，不静默
        st.session_state.pop(_CONFIRM_DELETE_FILE_KEY, None)
        st.error(f"删除失败：{exc}")
        return

    st.session_state.pop(_CONFIRM_DELETE_FILE_KEY, None)
    st.success(f"已删除「{truncate(filename or file_id, 24)}」，空间已更新。")
    st.rerun()


def _safe_summary(ctx: OwnerContext) -> dict | None:
    try:
        return file_service.storage_summary(ctx)
    except Exception as exc:  # noqa: BLE001
        st.caption(f"⚠️ 读取存储空间失败：{exc}")
        return None


def _format_size(value: object) -> str:
    return format_bytes(value)  # type: ignore[arg-type]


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
