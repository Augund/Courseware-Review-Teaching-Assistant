"""大纲展示：按章节排版 + 两个交互按钮。

返回值约定：
  "start_quiz" —— 用户点了「开始测验」
  "ask"        —— 用户想先问几句
  None         —— 没有操作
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
    """渲染大纲并返回用户选择。"""
    if show_heading:
        st.subheader("📘 复习大纲")
        st.caption(
            f"共 {len(outline.chapters)} 章、{len(outline.all_topics())} 个知识点"
        )

    with st.container(border=True):
        st.markdown(outline_to_markdown(outline))

    col1, col2 = st.columns([1, 1])
    with col1:
        start = st.button(
            "▶️ 开始测验",
            key=f"start_quiz_{review_id}",
            type="primary",
            use_container_width=True,
        )
    with col2:
        ask = st.button(
            "💬 先问几个问题",
            key=f"ask_outline_{review_id}",
            use_container_width=True,
        )

    if start:
        return "start_quiz"
    if ask:
        return "ask"
    return None


__all__ = ["render_outline"]
