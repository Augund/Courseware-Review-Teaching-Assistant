"""Shared UI components and pure formatting functions.

Pure functions (markdown generation, time formatting, stage labels) all live here,
so they can be tested directly without a Streamlit runtime.
"""

from __future__ import annotations

from typing import Any

import streamlit as st

from models.flow_state import ReviewStage
from models.grading_models import GradingReport, GradingStatus
from models.outline_models import CourseOutline, ImportanceLevel

#: stage → display label
STAGE_LABELS: dict[str, str] = {
    ReviewStage.IDLE.value: "Waiting for courseware",
    ReviewStage.OUTLINE.value: "Organizing outline",
    ReviewStage.AWAITING_OUTLINE_CONFIRM.value: "Waiting for outline confirmation",
    ReviewStage.EXAM.value: "Generating quiz",
    ReviewStage.AWAITING_ANSWERS.value: "Answering",
    ReviewStage.GRADING.value: "Grading",
    ReviewStage.RECOMMENDATION.value: "Generating recommendations",
    ReviewStage.COMPLETED.value: "Completed",
    ReviewStage.FAILED.value: "Interrupted",
}

STAGE_HINTS: dict[str, str] = {
    ReviewStage.IDLE.value: "Upload a courseware file (PDF / DOCX / PPTX / TXT / MD), then click '▶️ Start' to begin.",
    ReviewStage.AWAITING_OUTLINE_CONFIRM.value: "Review the outline; confirm it to start the quiz.",
    ReviewStage.AWAITING_ANSWERS.value: "Submit once you have answered all questions; grading starts right away.",
    ReviewStage.COMPLETED.value: "You can generate a new quiz, or practice only your mistakes.",
}

IMPORTANCE_LABELS = {
    ImportanceLevel.HIGH: "🔴 Key",
    ImportanceLevel.MEDIUM: "🟡 Normal",
    ImportanceLevel.LOW: "⚪ Awareness",
}

STATUS_LABELS = {
    GradingStatus.CORRECT: "✅ Correct",
    GradingStatus.PARTIAL: "🟡 Partially correct",
    GradingStatus.INCORRECT: "❌ Incorrect",
    GradingStatus.UNANSWERED: "⬜ Unanswered",
}

QUESTION_TYPE_LABELS = {
    "multiple_choice": "Multiple choice",
    "true_false": "True/False",
    "fill_in_blank": "Fill in the blank",
    "short_answer": "Short answer",
}


# ---------------------------------------------------------------------------
# Formatting
# ---------------------------------------------------------------------------
def fmt_dt(value: Any) -> str:
    """Compact an ISO timestamp to 'YYYY-MM-DD HH:MM'."""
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
# Markdown generation
# ---------------------------------------------------------------------------
def outline_to_markdown(outline: CourseOutline) -> str:
    """Render the outline as readable Markdown for chat."""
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
                lines.append(f"  - 📖 **{definition.term}**: {definition.definition}")
        lines.append("")

    if outline.important_concepts:
        lines.append("**Core concepts**: " + ", ".join(outline.important_concepts))
    if outline.key_points:
        lines.append("")
        lines.append("**Overall exam points**:")
        for point in outline.key_points:
            lines.append(f"- {point}")
    return "\n".join(lines).strip()


def report_to_markdown(report: GradingReport) -> str:
    """Score summary (for chat history and history replay)."""
    lines = [
        f"## {score_emoji(report.percent_score)} Score this time {report.percent_score:g} / 100",
        "",
        f"- Raw score: {report.awarded_total:g} / {report.raw_total:g}",
        f"- Number of questions: {len(report.grades)}",
    ]
    weak = [w.knowledge_point for w in report.weak_points]
    lines.append("- Weak knowledge points: " + (", ".join(weak) if weak else "No obvious weak points"))
    if report.recommendations:
        lines.append("")
        lines.append("**Study recommendations**")
        for item in report.recommendations[:5]:
            lines.append(f"- **{item.knowledge_point}**: {item.advice}")
    return "\n".join(lines)


def report_summary_counts(report: GradingReport) -> dict[str, int]:
    """Question counts for correct / partially correct / incorrect / unanswered."""
    counts = {"correct": 0, "partial": 0, "incorrect": 0, "unanswered": 0}
    for grade in report.grades:
        counts[grade.grading_status.value] = counts.get(grade.grading_status.value, 0) + 1
    return counts


def format_attempt_label(summary: dict[str, Any]) -> str:
    """History quiz dropdown label, e.g. "Quiz #2 · 12-13 16:57 · Score 72"."""
    attempt = summary.get("attempt_no") or 1
    stamp = fmt_dt(summary.get("created_at"))[5:]  # drop the year to save space
    score = summary.get("percent_score")
    parts = [f"Quiz #{attempt}"]
    if stamp and stamp != "—":
        parts.append(stamp)
    if summary.get("question_count"):
        parts.append(f"{summary['question_count']} questions")
    if score is None:
        parts.append("Not graded")
    else:
        parts.append(f"Score {score:g}")
    return " · ".join(parts)


# ---------------------------------------------------------------------------
# Original-question review (key function: questions stay viewable after submission)
# ---------------------------------------------------------------------------
#: Student-answer fields and grading-result fields share exact names, avoiding two mismatched naming schemes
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
    """Merge "public exam snapshot + user answers + per-question grading results" into per-question review rows.

    All parameters are pure data (from `to_public_dict()` and `graded_answers()`);
    the function does not touch the database and has no source of standard answers, so it can be tested offline.

    * Question text, options, type, and marks **come only from the public exam snapshot**; grading never rewrites them;
    * Before grading, `grades` is empty, so rows have only questions and user answers;
    * After grading, merges in score, standard answer, and explanation.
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
        # The user answer submitted at submission time is authoritative (the copy in the grading result is only a fallback)
        if answer:
            row["user_answer"] = answer
        row["status_label"] = (
            STATUS_LABELS.get(row.get("grading_status"), row.get("grading_status"))
            if row["graded"]
            else "🕓 Pending grading"
        )
        rows.append(row)
    return rows


def _safe_markdown(text: Any) -> str:
    """Safely put arbitrary text into Markdown: fall back to a plain-text block when HTML tags appear.

    `unsafe_allow_html` is not used, so model-provided content cannot inject HTML.
    """
    value = str(text or "").strip()
    if "<" in value and ">" in value:
        return "```\n" + value + "\n```"
    return value or "(empty)"


def render_question_review(
    rows: list[dict[str, Any]],
    *,
    show_answers: bool = True,
) -> None:
    """Render the per-question review read-only.

    `show_answers=True` for after grading (standard answer + explanation);
    `show_answers=False` for after submitting while waiting for grading (only questions, options, and the user's answers).
    """
    if not rows:
        st.info("This quiz has no questions to review.")
        return

    for row in rows:
        if row.get("graded"):
            title = (
                f"{row['status_label']} · Question {row['index']} · "
                f"{row.get('awarded_marks', 0):g}/{row.get('full_marks', row.get('marks') or 0):g} pts"
            )
            expanded = row.get("grading_status") != "correct"
        else:
            title = f"Question {row['index']} · {row.get('question_type_label', '')}"
            expanded = False

        with st.expander(title, expanded=expanded):
            meta = [row.get("question_type_label") or ""]
            if row.get("chapter"):
                meta.append(str(row["chapter"]))
            if row.get("knowledge_point"):
                meta.append(f"Knowledge point: {row['knowledge_point']}")
            st.caption(" · ".join(part for part in meta if part))

            st.markdown(_safe_markdown(row.get("question")))
            options = row.get("options")
            if options:
                st.markdown("\n".join(f"- {_safe_markdown(option)}" for option in options))

            st.markdown("**Your answer**")
            st.markdown(f"> {_safe_markdown(row.get('user_answer') or '(Unanswered)')}")

            if show_answers and row.get("graded"):
                st.markdown("**Standard answer**")
                st.markdown(f"> {_safe_markdown(row.get('standard_answer'))}")
                if row.get("explanation"):
                    st.markdown("**Grading explanation**")
                    st.markdown(_safe_markdown(row.get("explanation")))
                if row.get("score_basis"):
                    st.caption(f"Score basis: {row['score_basis']}")


def courseware_option_label(item: dict[str, Any]) -> str:
    """Option label for the "use uploaded courseware" picker: name · size · parse state.

    Pure and testable: the picker passes it as `format_func` of the radio.
    """
    name = str(item.get("original_filename") or "Untitled file")
    size = fmt_file_size(item.get("file_size"))
    parsed = "Parsed ✅" if item.get("has_text") else "Not parsed ⚠️"
    parts = [name]
    if size:
        parts.append(size)
    parts.append(parsed)
    return " · ".join(parts)


def fmt_file_size(value: Any) -> str:
    """Human-readable size (B / KB / MB) without importing the storage service into the UI layer."""
    try:
        size = int(value or 0)
    except (TypeError, ValueError):
        return ""
    if size <= 0:
        return ""
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} KB"
    return f"{size / (1024 * 1024):.2f} MB"


def render_courseware_picker_card(
    items: list[dict[str, Any]],
    *,
    session_id: str,
    question_count: int = 5,
    llm_ready: bool = True,
) -> dict[str, Any] | None:
    """Render the "use uploaded courseware" card and return the user's choice.

    Shown in the chat area when the current conversation has no courseware bound yet.

    Returns:
      {"file_id": <picked file id>, "bind_only": False} — start the review with this file;
      {"file_id": <picked file id>, "bind_only": True}  — no model configured: bind the file now
                                                          (the button was clicked while disabled,
                                                          so the click may be a stale/debounced one);
      {"open_upload": True}                             — the user asked to open the upload entry;
      None                                              — no action.

    Interaction constraints:
      * Single selection: one `review_records.file_id` primary reference per review;
      * With a model not configured yet (`llm_ready=False`) the primary button is disabled and a
        setup hint is shown; the binding itself is saved by the caller beforehand, so after the
        key is configured the same button continues;
      * With no uploaded courseware at all, the card shows an empty-state hint plus an upload entry.
    """
    if not items:
        with st.container(border=True):
            st.markdown("#### 📂 Use uploaded courseware")
            st.info(
                "No uploaded courseware yet. Please upload a PDF / DOCX / PPTX / TXT / MD file "
                "in the upload area (`📤 Upload courseware`) below first."
            )
            if st.button(
                "📤 Open upload area",
                key=f"picker_open_upload_{session_id}",
                use_container_width=True,
            ):
                return {"open_upload": True}
        return None

    with st.container(border=True):
        st.markdown("#### 📂 Use uploaded courseware")
        st.caption(
            "This conversation has no courseware yet. Pick one of your uploaded files to start the review — "
            "the outline is generated first, then the quiz."
        )
        options = [str(item["id"]) for item in items]
        labels = {str(item["id"]): courseware_option_label(item) for item in items}
        picked = st.radio(
            "Choose an uploaded courseware",
            options=options,
            index=0,
            format_func=lambda fid: labels.get(fid, fid),
            key=f"picker_radio_{session_id}",
            label_visibility="collapsed",
        )

        clicked = st.button(
            f"▶️ Select courseware and start review ({question_count} questions)",
            key=f"picker_start_{session_id}",
            type="primary",
            use_container_width=True,
            disabled=not llm_ready,
        )

        if not llm_ready:
            st.error(
                "Starting the review needs a model, but no model is configured yet. "
                "Please set OPENAI_API_KEY / OPENAI_MODEL (OPENAI_BASE_URL optional) in Streamlit Secrets, "
                "then click the button again."
            )
            st.info(
                "The chosen courseware is still attached and saved — nothing is lost; "
                "after the key is configured, click the button again to continue."
            )
            # The button is disabled without a model, but Streamlit can report a click on a
            # button that was enabled in the previous run. Bind the file without starting.
            if clicked and picked:
                return {"file_id": str(picked), "bind_only": True}
            return None

        if clicked and picked:
            return {"file_id": str(picked), "bind_only": False}
    return None


def render_report_view(
    report: dict[str, Any],
    *,
    key_prefix: str,
    read_only_reason: str | None = None,
) -> str | None:
    """Render the read-only score review; action buttons appear only when continuing is allowed.

    Returns:
      "retake" / "retake_weak" — the user clicked a button
      None                      — read-only mode or no action
    """
    st.subheader(f"{score_emoji(report.get('percent_score') or 0)} Results")

    percent = report.get("percent_score")
    if percent is None:
        st.info("This quiz has not been graded yet.")
        col1, col2 = st.columns(2)
        col1.metric("Score (out of 100)", "—")
        col2.metric("Raw score", "—")
    else:
        col1, col2, col3 = st.columns(3)
        col1.metric("Score (out of 100)", f"{percent:g}")
        col2.metric(
            "Raw score",
            f"{report.get('awarded_total', 0):g} / {report.get('raw_total', 0):g}",
        )
        counts = report.get("counts") or {}
        total = sum(counts.values()) or 0
        col3.metric("Correct questions", f"{counts.get('correct', 0)} / {total}")
        st.progress(min(max(percent / 100, 0.0), 1.0))
        summary_cols = st.columns(4)
        summary_cols[0].caption(f"✅ Correct {counts.get('correct', 0)}")
        summary_cols[1].caption(f"🟡 Partial {counts.get('partial', 0)}")
        summary_cols[2].caption(f"❌ Incorrect {counts.get('incorrect', 0)}")
        summary_cols[3].caption(f"⬜ Unanswered {counts.get('unanswered', 0)}")

    st.markdown("### Question-by-question grading")
    render_question_review(report.get("rows") or [], show_answers=True)

    weak_points = report.get("weak_points") or []
    if weak_points:
        st.markdown("### 🎯 Weak knowledge points")
        for weak in weak_points:
            mastery_value = float(weak.get("mastery") or 0.0)
            st.progress(
                min(max(mastery_value, 0.0), 1.0),
                text=f"{weak.get('knowledge_point')} · Score ratio {mastery_value * 100:.0f}%",
            )
    elif percent is not None:
        st.success("No obvious weak knowledge points this time — keep it up.")

    recommendations = report.get("recommendations") or []
    if recommendations:
        st.markdown("### 📚 Study recommendations")
        for item in recommendations:
            priority = int(item.get("priority") or 3)
            prefix = "🔴" if priority <= 2 else "🟡" if priority == 3 else "⚪"
            st.markdown(
                f"- {prefix} **{item.get('knowledge_point')}**: {item.get('advice')}"
            )

    if read_only_reason:
        st.caption(read_only_reason)
        return None

    st.divider()
    col1, col2 = st.columns(2)
    with col1:
        retake = st.button(
            "🔄 Another quiz",
            key=f"retake_{key_prefix}",
            type="primary",
            use_container_width=True,
        )
    with col2:
        retake_weak = st.button(
            "🎯 Practice mistakes only",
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
    "courseware_option_label",
    "fmt_dt",
    "fmt_file_size",
    "format_attempt_label",
    "outline_to_markdown",
    "question_type_label",
    "render_courseware_picker_card",
    "render_question_review",
    "render_report_view",
    "report_summary_counts",
    "report_to_markdown",
    "score_emoji",
    "stage_label",
    "truncate",
]
