"""个人 AI 复习 Agent —— Streamlit 入口。

这个文件刻意保持很薄：
  1. 页面配置
  2. 设备身份门禁（未绑定 → 只显示绑定页）
  3. 交给 ui.chat 渲染主界面

所有业务逻辑都在 services / agents / flows / database 里，方便测试与复用。
"""

from __future__ import annotations

import streamlit as st

st.set_page_config(
    page_title="AI 复习助教",
    page_icon="🎓",
    layout="centered",
    initial_sidebar_state="expanded",
)

from ui.chat import render_chat_page  # noqa: E402  (必须在 set_page_config 之后导入 UI)
from ui.device_binding import render_binding_gate  # noqa: E402

# 未绑定设备时，render_binding_gate 只渲染绑定界面并返回 None
ctx = render_binding_gate()
if ctx is None:
    st.stop()

render_chat_page(ctx)
