"""Sidebar: session switching / history / courseware list + storage / device management / status.

The sidebar only handles "selection" and never runs Agents — all time-consuming operations live in the
main-area stage panel, so opening Device Management does not accidentally trigger a model call.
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
_CONFIRM_DELETE_MANAGE_KEY = "_confirm_delete_manage_file"
_UPLOAD_FLASH_KEY = "_sidebar_upload_flash"
#: Dedup signature of the sidebar uploader; kept separate from the chat uploader's
#: `_last_upload_sig` so one picker clearing its state never triggers a re-upload by the other.
_SIDEBAR_UPLOAD_SIG_KEY = "_sidebar_upload_sig"


def render_sidebar(ctx: OwnerContext) -> str:
    """Render the sidebar and return the currently selected session_id."""
    with st.sidebar:
        st.markdown("## 🎓 AI Study Assistant")
        st.caption(f"Device: {ctx.device_name or 'Unnamed'} · Owner `{ctx.owner_id[:8]}…`")

        if st.button("➕ New study session", use_container_width=True, type="primary"):
            session = chat_service.create_session(ctx)
            st.session_state["session_id"] = session["id"]
            _clear_upload_signature()
            st.rerun()

        sessions = _safe_sessions(ctx)
        current_id = _resolve_current_session(sessions)

        st.markdown("### 🗂️ Past sessions")
        if not sessions:
            st.caption("No sessions yet. Click the button above to create one.")
        else:
            options = [s["id"] for s in sessions]
            index = options.index(current_id) if current_id in options else 0
            chosen = st.radio(
                "Choose a session",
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

        _render_rename_control(ctx, sessions, current_id)
        _render_delete_control(ctx, sessions, current_id)

        st.divider()
        _render_courseware(ctx, current_id)

        st.divider()
        _render_manage_database_file(ctx)

        st.divider()
        with st.expander("🔐 Device management", expanded=False):
            render_device_management(ctx)

        st.divider()
        _render_system_status(ctx)

        return current_id


# ---------------------------------------------------------------------------
# Sessions
# ---------------------------------------------------------------------------
def _safe_sessions(ctx: OwnerContext) -> list[dict]:
    try:
        return chat_service.list_sessions(ctx)
    except Exception as exc:  # noqa: BLE001
        st.error(f"Failed to load sessions: {exc}")
        return []


def _resolve_current_session(sessions: list[dict]) -> str:
    """Determine the current session: prefer session_state, otherwise the most recent."""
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


def _render_rename_control(ctx: OwnerContext, sessions: list[dict], current_id: str) -> None:
    """Rename the current session (persisted to Supabase via chat_service.rename_session)."""
    if not sessions or not current_id:
        return
    current = next((s for s in sessions if s["id"] == current_id), None)
    if current is None:
        return

    with st.expander("✏️ Rename session", expanded=False):
        new_title = st.text_input(
            "New session name",
            value=current.get("title") or "",
            max_chars=200,
            key=f"rename_input_{current_id}",
            label_visibility="collapsed",
            placeholder="Enter a new session name",
        )
        if st.button("Save name", key=f"rename_session_{current_id}", use_container_width=True):
            title = (new_title or "").strip()
            if not title:
                st.warning("The session name cannot be empty.")
                return
            if len(title) > 200:
                st.warning("The session name is too long (max 200 characters).")
                return
            if title == (current.get("title") or ""):
                st.info("The name is unchanged.")
                return
            try:
                chat_service.rename_session(ctx, current_id, title)
            except Exception as exc:  # noqa: BLE001
                st.error(f"Rename failed: {exc}")
                return
            # The chat header re-reads the session on every run, so the new name shows there too.
            st.success(f"Renamed to '{truncate(title, 30)}'.")
            st.rerun()


def _render_delete_control(ctx: OwnerContext, sessions: list[dict], current_id: str) -> None:
    if not sessions or not current_id:
        return

    with st.expander("🗑️ Delete session", expanded=False):
        st.caption("After deletion the chat history is hidden from the list (kept in the database and can be restored manually).")

        if st.session_state.get(_CONFIRM_DELETE_KEY) == current_id:
            st.warning("Delete the current session? This cannot be undone in the UI.")
            col1, col2 = st.columns(2)
            if col1.button("Confirm deletion", key="do_delete_session", type="primary", use_container_width=True):
                try:
                    chat_service.delete_session(ctx, current_id)
                except Exception as exc:  # noqa: BLE001
                    st.error(f"Delete failed: {exc}")
                else:
                    st.session_state.pop(_CONFIRM_DELETE_KEY, None)
                    st.session_state.pop("session_id", None)
                    _clear_upload_signature()
                    st.success("Deleted")
                    st.rerun()
            if col2.button("Cancel", key="cancel_delete_session", use_container_width=True):
                st.session_state.pop(_CONFIRM_DELETE_KEY, None)
                st.rerun()
        else:
            if st.button("Delete current session", key="ask_delete_session", use_container_width=True):
                st.session_state[_CONFIRM_DELETE_KEY] = current_id
                st.rerun()


# ---------------------------------------------------------------------------
# Courseware + storage
# ---------------------------------------------------------------------------
def _render_courseware(ctx: OwnerContext, session_id: str) -> None:
    st.markdown("### 📎 This session uploaded courseware")

    try:
        files = file_service.list_courseware(ctx, session_id=session_id or None, limit=20)
    except Exception as exc:  # noqa: BLE001
        st.error(f"Failed to load courseware: {exc}")
        return

    if not files:
        st.caption("This session has no courseware yet.")
        return

    for row in files:
        _render_courseware_item(ctx, row)


def _render_manage_database_file(ctx: OwnerContext) -> None:
    """'Manage Database File': upload + delete any courseware of this Owner, and the storage quota.

    Sidebar only: these actions never call an Agent. Capacity statistics (used / remaining /
    1 GB total) live here now, next to the operations that change them.
    """
    with st.expander("📂 Manage Database File", expanded=False):
        _render_upload_control(ctx)
        st.divider()
        _render_storage_panel(_safe_summary(ctx))
        st.divider()
        _render_manage_file_list(ctx)


def _render_upload_control(ctx: OwnerContext) -> None:
    """Upload a courseware file to the Owner's storage (50 MB per file, 1 GB project quota)."""
    uploaded = st.file_uploader(
        "Upload a courseware file",
        type=["pdf", "docx", "pptx", "txt", "md"],
        key="sidebar_uploader",
    )
    st.caption("Uploaded files are available in the chat card '📂 Use uploaded courseware'.")
    if uploaded is None:
        # This picker was cleared (or the page was refreshed): forget only the sidebar's own
        # signature so the same file can be uploaded again. Never touch the chat uploader's key.
        st.session_state.pop(_SIDEBAR_UPLOAD_SIG_KEY, None)
        return

    # Size / quota preflight before touching Storage; file_service repeats the same check.
    try:
        data = uploaded.getvalue()
    except Exception as exc:  # noqa: BLE001
        st.error(f"Failed to read the uploaded file: {exc}")
        return
    signature = f"{uploaded.name}::{len(data)}"
    if st.session_state.get(_SIDEBAR_UPLOAD_SIG_KEY) == signature:
        return  # already handled in this session (Streamlit re-sends the file on every rerun)
    preflight = file_service.check_upload_size(len(data))
    if preflight:
        st.error(preflight)
        st.session_state[_SIDEBAR_UPLOAD_SIG_KEY] = signature
        return

    try:
        record = file_service.upload_courseware(ctx, None, uploaded.name, data)
    except Exception as exc:  # noqa: BLE001
        message = str(exc)
        if "Not enough" in message or "exceeds" in message or "too large" in message:
            st.error(f"Courseware could not be saved: {message}")
        else:
            st.error(f"Upload failed: {message}")
        return

    # The file is now available in the "Use uploaded courseware" card; refresh the sidebar.
    st.session_state[_SIDEBAR_UPLOAD_SIG_KEY] = signature
    st.session_state[_UPLOAD_FLASH_KEY] = record["original_filename"]
    st.rerun()


def _render_manage_file_list(ctx: OwnerContext) -> None:
    """Delete courseware of this Owner (Storage object first, then metadata — in file_service)."""
    flash = st.session_state.pop(_UPLOAD_FLASH_KEY, None)
    if flash:
        st.success(f"Uploaded '{truncate(flash, 30)}'.")

    try:
        files = file_service.list_courseware(ctx, limit=50)
    except Exception as exc:  # noqa: BLE001
        st.error(f"Failed to load courseware: {exc}")
        return

    if not files:
        st.caption("No uploaded courseware yet.")
        return

    for row in files:
        _render_manage_file_item(ctx, row)


def _render_manage_file_item(ctx: OwnerContext, row: dict) -> None:
    file_id = row["id"]
    with st.container(border=True):
        st.markdown(f"**{truncate(row['original_filename'], 30)}**")
        st.caption(
            f".{row.get('file_type')} · {_format_size(row.get('file_size'))} · {fmt_dt(row.get('created_at'))}"
        )
        if st.session_state.get(_CONFIRM_DELETE_MANAGE_KEY) == file_id:
            st.warning("Deletion cannot be undone and frees up storage.")
            col1, col2 = st.columns(2)
            if col1.button("Confirm deletion", key=f"do_del_manage_file_{file_id}", type="primary"):
                _delete_file(ctx, file_id, row.get("original_filename"))
            if col2.button("Cancel", key=f"cancel_del_manage_file_{file_id}"):
                st.session_state.pop(_CONFIRM_DELETE_MANAGE_KEY, None)
                st.rerun()
        else:
            if st.button("🗑️ Delete", key=f"ask_del_manage_file_{file_id}"):
                st.session_state[_CONFIRM_DELETE_MANAGE_KEY] = file_id
                st.rerun()


def _render_storage_panel(summary: dict | None) -> None:
    """Total project capacity / used / remaining / courseware count / per-file limit."""
    with st.container(border=True):
        if summary is None:
            st.caption("⚠️ Storage statistics are unavailable (check whether the 0004 migration has been run).")
            return

        st.markdown("#### 💾 Storage")
        st.progress(
            min(max(summary.get("percent", 0.0) / 100, 0.0), 1.0),
            text=f"Used {summary['used_label']} / {summary['total_label']}"
            f" ({summary.get('percent', 0):g}%)",
        )

        col1, col2 = st.columns(2)
        col1.metric("Used", summary["used_label"])
        col2.metric("Remaining", summary["remaining_label"])

        col3, col4 = st.columns(2)
        count = summary.get("courseware_count")
        col3.metric("Courseware files", "—" if count is None else f"{count}")
        col4.metric("Per-file limit", summary["max_upload_label"])

        if summary.get("reserved_bytes"):
            st.caption(f"Of which {summary['reserved_label']} is held by other uploads (temporary reservation).")
        st.caption(
            "The total capacity is a quota configured by this app (STORAGE_TOTAL_MB); "
            "used space comes from actual Supabase Storage object statistics."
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
        st.caption("Parsed ✅" if has_text else "Not parsed ⚠️")

        if st.session_state.get(_CONFIRM_DELETE_FILE_KEY) == file_id:
            st.warning("Deletion cannot be undone and frees up storage.")
            col1, col2 = st.columns(2)
            if col1.button("Confirm deletion", key=f"do_del_file_{file_id}", type="primary"):
                _delete_file(ctx, file_id, row.get("original_filename"))
            if col2.button("Cancel", key=f"cancel_del_file_{file_id}"):
                st.session_state.pop(_CONFIRM_DELETE_FILE_KEY, None)
                st.rerun()
        else:
            if st.button("🗑️ Delete", key=f"ask_del_file_{file_id}"):
                st.session_state[_CONFIRM_DELETE_FILE_KEY] = file_id
                st.rerun()


def _delete_file(ctx: OwnerContext, file_id: str, filename: str | None) -> None:
    try:
        file_service.delete_courseware(ctx, file_id)
    except Exception as exc:  # noqa: BLE001 - state the failure clearly, never silently
        st.session_state.pop(_CONFIRM_DELETE_FILE_KEY, None)
        st.session_state.pop(_CONFIRM_DELETE_MANAGE_KEY, None)
        st.error(f"Delete failed: {exc}")
        return

    st.session_state.pop(_CONFIRM_DELETE_FILE_KEY, None)
    st.session_state.pop(_CONFIRM_DELETE_MANAGE_KEY, None)
    _clear_upload_signature()
    st.success(f"Deleted '{truncate(filename or file_id, 24)}'; storage updated.")
    st.rerun()


def _safe_summary(ctx: OwnerContext) -> dict | None:
    try:
        return file_service.storage_summary(ctx)
    except Exception as exc:  # noqa: BLE001
        st.caption(f"⚠️ Failed to load storage statistics: {exc}")
        return None


def _format_size(value: object) -> str:
    return format_bytes(value)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Status
# ---------------------------------------------------------------------------
def _render_system_status(ctx: OwnerContext) -> None:
    from agents.crewai_runtime import get_llm_config

    llm = get_llm_config()
    st.markdown("### ⚙️ Runtime status")
    if llm.is_ready:
        st.success(f"Model: `{llm.model}`", icon="✅")
    else:
        st.error(
            "No model configured. Please set OPENAI_API_KEY / OPENAI_MODEL "
            "(OPENAI_BASE_URL optional) in Streamlit Secrets.",
            icon="⚠️",
        )
    st.caption(f"Device ID: `{(ctx.device_id or '—')[:8]}…`")


def _clear_upload_signature() -> None:
    st.session_state.pop("_last_upload_sig", None)
    st.session_state.pop(_SIDEBAR_UPLOAD_SIG_KEY, None)


__all__ = ["render_sidebar"]
