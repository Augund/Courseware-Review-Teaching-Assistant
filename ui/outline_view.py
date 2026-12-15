"""Outline display: laid out by chapter, with two interactive buttons.

Return value contract:
  "start_quiz" — the user clicked "Start quiz"
  "ask"        — the user wants to ask a few questions first
  None         — no action
"""

from __future__ import annotations

import streamlit as st

from models.outline_models import CourseOutline
from ui.components import outline_to_markdown


def render_outline(
    outline: CourseOutline,
    *,
    review_id: str,
    show_heading: bool = True,
) -> str | None:
    """Render the outline and return the user's choice."""
    if show_heading:
        st.subheader("📘 Study outline")
        st.caption(
            f"{len(outline.chapters)} chapters, {len(outline.all_topics())} knowledge points"
        )

    with st.container(border=True):
        st.markdown(outline_to_markdown(outline))

    col1, col2 = st.columns([1, 1])
    with col1:
        start = st.button(
            "▶️ Start quiz",
            key=f"start_quiz_{review_id}",
            type="primary",
            use_container_width=True,
        )
    with col2:
        ask = st.button(
            "💬 Ask a few questions first",
            key=f"ask_outline_{review_id}",
            use_container_width=True,
        )

    if start:
        return "start_quiz"
    if ask:
        return "ask"
    return None


__all__ = ["render_outline"]
