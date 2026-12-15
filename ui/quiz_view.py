"""Quiz answering UI.

Key constraints:
  * Uses only ExamQuestionPublic (public paper); standard answers and grading rubrics are not available here.
  * Batch submission via st.form, avoiding a rerun on every input change.
  * A confirmation checkbox is required before submitting; the submit button appears only once inside the form,
    which naturally prevents double clicks.
"""

from __future__ import annotations

import streamlit as st

from models.exam_models import ExamQuestionPublic, QuestionType
from ui.components import question_type_label


def render_quiz(
    questions: list[ExamQuestionPublic],
    *,
    review_id: str,
    total_marks: float,
) -> dict[str, str] | None:
    """Render the quiz; returns {question_id: answer} after the user confirms submission."""
    st.subheader("📝 Quiz")
    st.caption(f"{len(questions)} questions · raw total {total_marks:g} pts")

    answers: dict[str, str] = {}
    with st.form(key=f"quiz_form_{review_id}", clear_on_submit=False):
        for index, question in enumerate(questions, start=1):
            with st.container(border=True):
                st.markdown(
                    f"**Question {index}** · `{question_type_label(question.question_type)}` "
                    f"· {question.marks:g} pts"
                )
                if question.chapter:
                    st.caption(f"{question.chapter}")
                st.markdown(question.question)

                key = f"q_{review_id}_{question.question_id}"
                if question.question_type is QuestionType.MULTIPLE_CHOICE:
                    answers[question.question_id] = st.radio(
                        "Choose an answer",
                        options=question.options or [],
                        index=None,
                        key=key,
                        label_visibility="collapsed",
                    ) or ""
                elif question.question_type is QuestionType.TRUE_FALSE:
                    answers[question.question_id] = st.radio(
                        "True/False",
                        options=["True", "False"],
                        index=None,
                        horizontal=True,
                        key=key,
                        label_visibility="collapsed",
                    ) or ""
                elif question.question_type is QuestionType.FILL_IN_BLANK:
                    answers[question.question_id] = st.text_input(
                        "Fill in the blank",
                        key=key,
                        placeholder="Enter your answer",
                        label_visibility="collapsed",
                    )
                else:
                    answers[question.question_id] = st.text_area(
                        "Short answer",
                        key=key,
                        height=120,
                        placeholder="Answer in points; be clear about the key terms",
                        label_visibility="collapsed",
                    )

        confirmed = st.checkbox("I confirm submitting my answers", key=f"confirm_{review_id}")
        submitted = st.form_submit_button(
            "✅ Submit and grade", type="primary", use_container_width=True
        )

    if not submitted:
        return None

    if not confirmed:
        st.warning("Please check 'I confirm submitting my answers' first")
        return None

    missing = [q.question_id for q in questions if not (answers.get(q.question_id) or "").strip()]
    if missing:
        st.warning(f"{len(missing)} questions are still unanswered; unanswered questions score 0.")

    return {qid: (value or "").strip() for qid, value in answers.items()}


__all__ = ["render_quiz"]
