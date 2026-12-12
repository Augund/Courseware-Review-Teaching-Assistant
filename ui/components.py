"""UI 公共组件与纯格式化函数。

纯函数（markdown 生成、时间格式化、阶段文案）都放在这里，
好处是可以在没有 Streamlit 运行时的环境里直接测试。
"""

from __future__ import annotations

from typing import Any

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


__all__ = [
    "IMPORTANCE_LABELS",
    "QUESTION_TYPE_LABELS",
    "STAGE_HINTS",
    "STAGE_LABELS",
    "STATUS_LABELS",
    "fmt_dt",
    "outline_to_markdown",
    "question_type_label",
    "report_summary_counts",
    "report_to_markdown",
    "score_emoji",
    "stage_label",
    "truncate",
]
