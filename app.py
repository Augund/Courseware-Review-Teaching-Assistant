"""Personal AI Study Review Agent — Streamlit entry point.

This file is intentionally kept thin:
  1. Page configuration
  2. Device identity gate (unbound → show only the binding page)
  3. Hand off to ui.chat to render the main UI

All business logic lives in services / agents / flows / database for easy testing and reuse.
"""

from __future__ import annotations

import streamlit as st

st.set_page_config(
    page_title="AI Study Assistant",
    page_icon="🎓",
    layout="centered",
    initial_sidebar_state="expanded",
)

from ui.chat import render_chat_page  # noqa: E402  (UI must be imported after set_page_config)
from ui.device_binding import render_binding_gate  # noqa: E402

# When the device is unbound, render_binding_gate only renders the binding page and returns None
ctx = render_binding_gate()
if ctx is None:
    st.stop()

render_chat_page(ctx)
