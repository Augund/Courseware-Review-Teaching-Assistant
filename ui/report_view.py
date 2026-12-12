"""成绩报告界面。

返回值约定：
  "retake"      —— 重新出一套题
  "retake_weak" —— 只练错题
  None
"""

from __future__ import annotations

import streamlit as st

from models.grading_models import GradingReport, GradingStatus
from ui.components import (
    STATUS_LABELS,
    report_summary_counts,
    score_emoji,
)


def render_report(report: GradingReport, *, review_id: str) -> str | None:
    """渲染成绩报告并返回用户选择。"""
    st.subheader(f"{score_emoji(report.percent_score)} 成绩报告")

    col1, col2, col3 = st.columns(3)
    col1.metric("百分制得分", f"{report.percent_score:g}")
    col2.metric("原始得分", f"{report.awarded_total:g} / {report.raw_total:g}")
    counts = report_summary_counts(report)
    col3.metric("正确题数", f"{counts['correct']} / {len(report.grades)}")

    st.progress(min(max(report.percent_score / 100, 0.0), 1.0))

    summary_cols = st.columns(4)
    summary_cols[0].caption(f"✅ 正确 {counts['correct']}")
    summary_cols[1].caption(f"🟡 部分 {counts['partial']}")
    summary_cols[2].caption(f"❌ 错误 {counts['incorrect']}")
    summary_cols[3].caption(f"⬜ 未答 {counts['unanswered']}")

    # ------------------------------------------------------------------
    st.markdown("### 逐题批改")
    for index, grade in enumerate(report.grades, start=1):
        status = STATUS_LABELS.get(grade.grading_status, grade.grading_status.value)
        title = (
            f"{status} · 第 {index} 题 · "
            f"{grade.awarded_marks:g}/{grade.full_marks:g} 分"
        )
        with st.expander(title, expanded=grade.grading_status is not GradingStatus.CORRECT):
            if grade.knowledge_point:
                st.caption(f"知识点：{grade.knowledge_point}")
            st.markdown("**你的答案**")
            st.markdown(f"> {grade.user_answer or '（未作答）'}")
            st.markdown("**标准答案**")
            st.markdown(f"> {grade.standard_answer}")
            if grade.explanation:
                st.markdown("**批改说明**")
                st.markdown(grade.explanation)
            if grade.score_basis:
                st.caption(f"给分依据：{grade.score_basis}")

    # ------------------------------------------------------------------
    if report.weak_points:
        st.markdown("### 🎯 薄弱知识点")
        for weak in report.weak_points:
            mastery = f"{weak.mastery * 100:.0f}%"
            st.progress(min(max(weak.mastery, 0.0), 1.0), text=f"{weak.knowledge_point} · 得分率 {mastery}")
    else:
        st.success("本次没有明显薄弱知识点，保持这个状态。")

    if report.recommendations:
        st.markdown("### 📚 复习建议")
        for item in report.recommendations:
            prefix = "🔴" if item.priority <= 2 else "🟡" if item.priority == 3 else "⚪"
            st.markdown(f"- {prefix} **{item.knowledge_point}**：{item.advice}")

    # ------------------------------------------------------------------
    st.divider()
    col1, col2 = st.columns(2)
    with col1:
        retake = st.button(
            "🔄 再练一套", key=f"retake_{review_id}", type="primary", use_container_width=True
        )
    with col2:
        retake_weak = st.button(
            "🎯 只练错题",
            key=f"retake_weak_{review_id}",
            use_container_width=True,
            disabled=not report.weak_points,
        )

    if retake:
        return "retake"
    if retake_weak:
        return "retake_weak"
    return None


__all__ = ["render_report"]
