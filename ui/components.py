"""UI 公共组件与纯格式化函数。

纯函数（markdown 生成、时间格式化、阶段文案）都放在这里，
好处是可以在没有 Streamlit 运行时的环境里直接测试。
"""

from __future__ import annotations

from typing import Any

import streamlit as st

from models.flow_state import ReviewStage
from models.grading_models import GradingReport, GradingStatus
from models.outline_models import CourseOutline, ImportanceLevel

#: 阶段 → 中文文案
STAGE_LABELS: dict[str, str] = {
    ReviewStage.IDLE.value: "等待课件",
    ReviewStage.OUTLINE.value: "正在整理大纲",
    ReviewStage.AWAITING_OUTLINE_CONFIRM.value: "等待确认大纲",
    ReviewStage.EXAM.value: "正在出题",
    ReviewStage.AWAITING_ANSWERS.value: "答题中",
    ReviewStage.GRADING.value: "正在批改",
    ReviewStage.RECOMMENDATION.value: "生成建议",
    ReviewStage.COMPLETED.value: "已完成",
    ReviewStage.FAILED.value: "已中断",
}

STAGE_HINTS: dict[str, str] = {
    ReviewStage.IDLE.value: "上传一份课件（PDF / DOCX / PPTX / TXT / MD）即可开始。",
    ReviewStage.AWAITING_OUTLINE_CONFIRM.value: "看看大纲是否符合预期，确认后开始测验。",
    ReviewStage.AWAITING_ANSWERS.value: "答完所有题目后提交，会立刻批改。",
    ReviewStage.COMPLETED.value: "可以重新出题，或只练错题。",
}

IMPORTANCE_LABELS = {
    ImportanceLevel.HIGH: "🔴 重点",
    ImportanceLevel.MEDIUM: "🟡 一般",
    ImportanceLevel.LOW: "⚪ 了解",
}

STATUS_LABELS = {
    GradingStatus.CORRECT: "✅ 正确",
    GradingStatus.PARTIAL: "🟡 部分正确",
    GradingStatus.INCORRECT: "❌ 错误",
    GradingStatus.UNANSWERED: "⬜ 未作答",
}

QUESTION_TYPE_LABELS = {
    "multiple_choice": "单选题",
    "true_false": "判断题",
    "fill_in_blank": "填空题",
    "short_answer": "简答题",
}


# ---------------------------------------------------------------------------
# 格式化
# ---------------------------------------------------------------------------
def fmt_dt(value: Any) -> str:
    """把 ISO 时间压缩成 'YYYY-MM-DD HH:MM'。"""
    if not value:
        return "—"
    text = str(value).replace("T", " ")
    if text.endswith("+00:00"):
        text = text[: -len("+00:00")]
    return text[:16]


def stage_label(stage: Any) -> str:
    key = stage.value if hasattr(stage, "value") else str(stage)
    return STAGE_LABELS.get(key, key)


def question_type_label(value: Any) -> str:
    key = value.value if hasattr(value, "value") else str(value)
    return QUESTION_TYPE_LABELS.get(key, key)


def truncate(text: str, limit: int = 120) -> str:
    text = (text or "").strip().replace("\n", " ")
    return text if len(text) <= limit else text[: limit - 1] + "…"


def score_emoji(percent: float) -> str:
    if percent >= 90:
        return "🏆"
    if percent >= 75:
        return "🎉"
    if percent >= 60:
        return "👍"
    return "💪"


# ---------------------------------------------------------------------------
# Markdown 生成
# ---------------------------------------------------------------------------
def outline_to_markdown(outline: CourseOutline) -> str:
    """把大纲渲染成聊天里可读的 Markdown。"""
    lines = [f"## 📘 {outline.course_name}", ""]
    for index, chapter in enumerate(outline.chapters, start=1):
        lines.append(f"### {index}. {chapter.title}")
        if chapter.summary:
            lines.append(f"_{chapter.summary}_")
        for topic in chapter.topics:
            badge = IMPORTANCE_LABELS.get(topic.importance, "")
            lines.append(f"- **{topic.name}** {badge}".rstrip())
            for point in topic.key_points:
                lines.append(f"  - {point}")
            for definition in topic.definitions:
                lines.append(f"  - 📖 **{definition.term}**：{definition.definition}")
        lines.append("")

    if outline.important_concepts:
        lines.append("**核心概念**：" + "、".join(outline.important_concepts))
    if outline.key_points:
        lines.append("")
        lines.append("**整体考点**：")
        for point in outline.key_points:
            lines.append(f"- {point}")
    return "\n".join(lines).strip()


def report_to_markdown(report: GradingReport) -> str:
    """成绩摘要（用于聊天记录与历史回放）。"""
    lines = [
        f"## {score_emoji(report.percent_score)} 本次得分 {report.percent_score:g} / 100",
        "",
        f"- 原始得分：{report.awarded_total:g} / {report.raw_total:g}",
        f"- 题目数量：{len(report.grades)}",
    ]
    weak = [w.knowledge_point for w in report.weak_points]
    lines.append("- 薄弱知识点：" + ("、".join(weak) if weak else "无明显薄弱点"))
    if report.recommendations:
        lines.append("")
        lines.append("**复习建议**")
        for item in report.recommendations[:5]:
            lines.append(f"- **{item.knowledge_point}**：{item.advice}")
    return "\n".join(lines)


def report_summary_counts(report: GradingReport) -> dict[str, int]:
    """正确 / 部分正确 / 错误 / 未作答 的题目数。"""
    counts = {"correct": 0, "partial": 0, "incorrect": 0, "unanswered": 0}
    for grade in report.grades:
        counts[grade.grading_status.value] = counts.get(grade.grading_status.value, 0) + 1
    return counts


def format_attempt_label(summary: dict[str, Any]) -> str:
    """历史测验下拉项文案，例如「测验 #2 · 12-13 16:57 · 得分 72」。"""
    attempt = summary.get("attempt_no") or 1
    stamp = fmt_dt(summary.get("created_at"))[5:]  # 去掉年份，省空间
    score = summary.get("percent_score")
    parts = [f"测验 #{attempt}"]
    if stamp and stamp != "—":
        parts.append(stamp)
    if summary.get("question_count"):
        parts.append(f"{summary['question_count']} 题")
    if score is None:
        parts.append("未批改")
    else:
        parts.append(f"得分 {score:g}")
    return " · ".join(parts)


# ---------------------------------------------------------------------------
# 原题回顾（提交后仍可查看题目的关键函数）
# ---------------------------------------------------------------------------
#: 学员答案字段与批改结果字段严格同名，避免两套命名失配
_REVIEW_GRADE_FIELDS = (
    "user_answer",
    "standard_answer",
    "full_marks",
    "awarded_marks",
    "grading_status",
    "explanation",
    "knowledge_point",
    "score_basis",
)


def build_question_review_rows(
    exam: dict[str, Any] | None,
    answers: dict[str, str] | None,
    grades: dict[str, dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    """把「公开试卷快照 + 用户答案 + 逐题批改结果」合并成逐题回顾行。

    参数全部是纯数据（来自 `to_public_dict()` 与 `graded_answers()`），
    函数本身不接触数据库，也没有任何标准答案来源，因此可以离线测试。

    * 题目文字、选项、题型、分值**只来自公开试卷快照**，批改不会改写它们；
    * 尚未批改时 `grades` 为空，行里只有题目与用户答案；
    * 批改后合并得分、标准答案与解释。
    """
    questions = list((exam or {}).get("questions") or [])
    answers = answers or {}
    grades = grades or {}

    rows: list[dict[str, Any]] = []
    for index, question in enumerate(questions, start=1):
        question_id = question.get("question_id") or f"q{index}"
        answer = answers.get(question_id) or ""
        grade = grades.get(question_id) or {}

        row: dict[str, Any] = {
            "index": index,
            "question_id": question_id,
            "question_type": question.get("question_type"),
            "question_type_label": question_type_label(question.get("question_type")),
            "question": question.get("question") or "",
            "options": list(question.get("options") or [])
            if question.get("options") is not None
            else None,
            "marks": question.get("marks"),
            "chapter": question.get("chapter"),
            "knowledge_point": question.get("knowledge_point"),
            "user_answer": answer or grade.get("user_answer") or "",
            "graded": bool(grade),
        }
        for field in _REVIEW_GRADE_FIELDS:
            if field in grade:
                row[field] = grade[field]
        # 用户答案以提交时保存的为准（批改结果里的副本只做兜底）
        if answer:
            row["user_answer"] = answer
        row["status_label"] = (
            STATUS_LABELS.get(row.get("grading_status"), row.get("grading_status"))
            if row["graded"]
            else "🕓 待批改"
        )
        rows.append(row)
    return rows


def _safe_markdown(text: Any) -> str:
    """把任意文本安全地放进 Markdown：遇到 HTML 标签就退化为纯文本块。

    不用 `unsafe_allow_html`，所以模型给出的内容无法注入 HTML。
    """
    value = str(text or "").strip()
    if "<" in value and ">" in value:
        return "```\n" + value + "\n```"
    return value or "（空）"


def render_question_review(
    rows: list[dict[str, Any]],
    *,
    show_answers: bool = True,
) -> None:
    """只读渲染逐题回顾。

    `show_answers=True` 用于批改后（标准答案 + 解释）；
    `show_answers=False` 用于提交后等待批改（只有题目、选项与用户答案）。
    """
    if not rows:
        st.info("这次测验没有可回顾的题目。")
        return

    for row in rows:
        if row.get("graded"):
            title = (
                f"{row['status_label']} · 第 {row['index']} 题 · "
                f"{row.get('awarded_marks', 0):g}/{row.get('full_marks', row.get('marks') or 0):g} 分"
            )
            expanded = row.get("grading_status") != "correct"
        else:
            title = f"第 {row['index']} 题 · {row.get('question_type_label', '')}"
            expanded = False

        with st.expander(title, expanded=expanded):
            meta = [row.get("question_type_label") or ""]
            if row.get("chapter"):
                meta.append(str(row["chapter"]))
            if row.get("knowledge_point"):
                meta.append(f"知识点：{row['knowledge_point']}")
            st.caption(" · ".join(part for part in meta if part))

            st.markdown(_safe_markdown(row.get("question")))
            options = row.get("options")
            if options:
                st.markdown("\n".join(f"- {_safe_markdown(option)}" for option in options))

            st.markdown("**你的答案**")
            st.markdown(f"> {_safe_markdown(row.get('user_answer') or '（未作答）')}")

            if show_answers and row.get("graded"):
                st.markdown("**标准答案**")
                st.markdown(f"> {_safe_markdown(row.get('standard_answer'))}")
                if row.get("explanation"):
                    st.markdown("**批改说明**")
                    st.markdown(_safe_markdown(row.get("explanation")))
                if row.get("score_basis"):
                    st.caption(f"给分依据：{row['score_basis']}")


def render_report_view(
    report: dict[str, Any],
    *,
    key_prefix: str,
    read_only_reason: str | None = None,
) -> str | None:
    """渲染只读成绩回顾；动作按钮只在允许继续作答时出现。

    返回值：
      "retake" / "retake_weak" —— 用户点了按钮
      None                      —— 只读模式或没有操作
    """
    st.subheader(f"{score_emoji(report.get('percent_score') or 0)} 成绩结果")

    percent = report.get("percent_score")
    if percent is None:
        st.info("这次测验还没有完成批改。")
        col1, col2 = st.columns(2)
        col1.metric("百分制得分", "—")
        col2.metric("原始得分", "—")
    else:
        col1, col2, col3 = st.columns(3)
        col1.metric("百分制得分", f"{percent:g}")
        col2.metric(
            "原始得分",
            f"{report.get('awarded_total', 0):g} / {report.get('raw_total', 0):g}",
        )
        counts = report.get("counts") or {}
        total = sum(counts.values()) or 0
        col3.metric("正确题数", f"{counts.get('correct', 0)} / {total}")
        st.progress(min(max(percent / 100, 0.0), 1.0))
        summary_cols = st.columns(4)
        summary_cols[0].caption(f"✅ 正确 {counts.get('correct', 0)}")
        summary_cols[1].caption(f"🟡 部分 {counts.get('partial', 0)}")
        summary_cols[2].caption(f"❌ 错误 {counts.get('incorrect', 0)}")
        summary_cols[3].caption(f"⬜ 未答 {counts.get('unanswered', 0)}")

    st.markdown("### 逐题批改")
    render_question_review(report.get("rows") or [], show_answers=True)

    weak_points = report.get("weak_points") or []
    if weak_points:
        st.markdown("### 🎯 薄弱知识点")
        for weak in weak_points:
            mastery_value = float(weak.get("mastery") or 0.0)
            st.progress(
                min(max(mastery_value, 0.0), 1.0),
                text=f"{weak.get('knowledge_point')} · 得分率 {mastery_value * 100:.0f}%",
            )
    elif percent is not None:
        st.success("本次没有明显薄弱知识点，保持这个状态。")

    recommendations = report.get("recommendations") or []
    if recommendations:
        st.markdown("### 📚 复习建议")
        for item in recommendations:
            priority = int(item.get("priority") or 3)
            prefix = "🔴" if priority <= 2 else "🟡" if priority == 3 else "⚪"
            st.markdown(
                f"- {prefix} **{item.get('knowledge_point')}**：{item.get('advice')}"
            )

    if read_only_reason:
        st.caption(read_only_reason)
        return None

    st.divider()
    col1, col2 = st.columns(2)
    with col1:
        retake = st.button(
            "🔄 再练一套",
            key=f"retake_{key_prefix}",
            type="primary",
            use_container_width=True,
        )
    with col2:
        retake_weak = st.button(
            "🎯 只练错题",
            key=f"retake_weak_{key_prefix}",
            use_container_width=True,
            disabled=not weak_points,
        )

    if retake:
        return "retake"
    if retake_weak:
        return "retake_weak"
    return None


__all__ = [
    "IMPORTANCE_LABELS",
    "QUESTION_TYPE_LABELS",
    "STAGE_HINTS",
    "STAGE_LABELS",
    "STATUS_LABELS",
    "build_question_review_rows",
    "fmt_dt",
    "format_attempt_label",
    "outline_to_markdown",
    "question_type_label",
    "render_question_review",
    "render_report_view",
    "report_summary_counts",
    "report_to_markdown",
    "score_emoji",
    "stage_label",
    "truncate",
]
