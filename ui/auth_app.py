"""Phase 2 acceptance Streamlit entry point (does not include the main chat UI).

Run:
    streamlit run ui/auth_app.py

Purpose: verify for real on a desktop and a phone
  1. First-time initialization / binding a device with the Owner Key
  2. Two devices get the same Owner ID
  3. Cross-device session reading and message writing
  4. Immediate invalidation after device revocation
  5. Identity persistence after refresh

Note: this file is only an independent acceptance bench for this phase, not the final chat UI (implemented in Phase 4).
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

st.set_page_config(page_title="Identity & Devices · Acceptance", page_icon="🔐", layout="centered")

ctx = render_binding_gate()
if ctx is None:
    st.stop()

st.title("🔐 Identity & Devices (Phase 2 acceptance)")
st.success(
    f"Authenticated · Device: {ctx.device_name} · Owner: `{ctx.owner_id[:8]}…`"
)

tab_devices, tab_shared, tab_diag = st.tabs(["Device management", "Cross-device data", "Diagnostics"])

# ---------------------------------------------------------------------------
# Tab 1: device management
# ---------------------------------------------------------------------------
with tab_devices:
    render_device_management(ctx)

# ---------------------------------------------------------------------------
# Tab 2: cross-device data (verifies phone/desktop share the same owner_id)
# ---------------------------------------------------------------------------
with tab_shared:
    st.caption(
        "Create a session on the desktop, then refresh this page on the phone — the same session should appear, "
        "and vice versa."
    )

    if st.button("Create a test session", type="primary"):
        try:
            session = chat_repository.create_session(
                ctx.owner_id, title=f"Acceptance session · {ctx.device_name}"
            )
            st.success(f"Created session {session['id'][:8]}…")
        except Exception as exc:  # noqa: BLE001
            st.error(f"Creation failed: {exc}")

    try:
        sessions = chat_repository.get_sessions(ctx.owner_id, limit=20)
    except Exception as exc:  # noqa: BLE001
        st.error(f"Failed to load sessions: {exc}")
        sessions = []

    st.markdown(f"The current Owner has **{len(sessions)}** sessions")
    if not sessions:
        st.info("No sessions yet. Click the button above to create one.")

    for session in sessions:
        with st.container(border=True):
            st.markdown(f"**{session['title']}**")
            st.caption(
                f"id={session['id'][:8]}… · stage={session['current_stage']} · "
                f"updated {str(session['updated_at'])[:19]}"
            )

            messages = chat_repository.get_messages(session["id"], ctx.owner_id, limit=50)
            st.caption(f"{len(messages)} messages")
            for message in messages[-3:]:
                st.text(f"{message['role']}: {message['content'][:80]}")

            # Go through guards' ownership check, also verifying that unauthorized access is rejected
            try:
                require_session(session["id"], ctx)
            except PermissionDeniedError:
                st.error("Ownership check failed (should not happen)")

            new_message = st.text_input(
                "Append a message", key=f"msg_{session['id']}", placeholder="Type and press Enter, then the button below"
            )
            if st.button("Write message", key=f"send_{session['id']}") and new_message.strip():
                chat_repository.save_message(
                    ctx.owner_id, session["id"], "user", new_message.strip()
                )
                st.rerun()

# ---------------------------------------------------------------------------
# Tab 3: diagnostics
# ---------------------------------------------------------------------------
with tab_diag:
    st.markdown("### Browser credentials")
    st.json(cookie_manager.diagnose())

    st.markdown("### Identity")
    st.write(
        {
            "owner_id": ctx.owner_id,
            "device_id": ctx.device_id,
            "device_name": ctx.device_name,
            "authenticated": ctx.authenticated,
        }
    )

    st.markdown("### Refresh persistence test")
    st.caption("Press F5 to refresh this page; if you stay on this page, credential persistence works.")

    if st.button("Unbind and sign out (dangerous)"):
        try:
            device_auth.unbind_current_device(ctx)
        except AuthError as exc:
            st.error(str(exc))
        else:
            st.rerun()
