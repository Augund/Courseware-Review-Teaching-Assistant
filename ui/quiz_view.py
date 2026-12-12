"""答题界面。

关键约束：
  * 只使用 ExamQuestionPublic（公开卷），这里拿不到标准答案与评分规则。
  * 用 st.form 批量提交，避免每改一个输入框就 rerun。
  * 提交前必须勾选确认；提交按钮只在表单内出现一次，天然防连点。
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
    """渲染试卷；用户确认提交后返回 {question_id: answer}。"""
    st.subheader("📝 测验")
    st.caption(f"共 {len(questions)} 题 · 原始总分 {total_marks:g} 分")

    answers: dict[str, str] = {}
    with st.form(key=f"quiz_form_{review_id}", clear_on_submit=False):
        for index, question in enumerate(questions, start=1):
            with st.container(border=True):
                st.markdown(
                    f"**第 {index} 题** · `{question_type_label(question.question_type)}` "
                    f"· {question.marks:g} 分"
                )
                if question.chapter:
                    st.caption(f"{question.chapter}")
                st.markdown(question.question)

                key = f"q_{review_id}_{question.question_id}"
                if question.question_type is QuestionType.MULTIPLE_CHOICE:
                    answers[question.question_id] = st.radio(
                        "选择答案",
                        options=question.options or [],
                        index=None,
                        key=key,
                        label_visibility="collapsed",
                    ) or ""
                elif question.question_type is QuestionType.TRUE_FALSE:
                    answers[question.question_id] = st.radio(
                        "判断",
                        options=["对", "错"],
                        index=None,
                        horizontal=True,
                        key=key,
                        label_visibility="collapsed",
                    ) or ""
                elif question.question_type is QuestionType.FILL_IN_BLANK:
                    answers[question.question_id] = st.text_input(
                        "填空",
                        key=key,
                        placeholder="填写答案",
                        label_visibility="collapsed",
                    )
                else:
                    answers[question.question_id] = st.text_area(
                        "简答",
                        key=key,
                        height=120,
                        placeholder="分点作答，写清楚关键词",
                        label_visibility="collapsed",
                    )

        confirmed = st.checkbox("我确认提交答案", key=f"confirm_{review_id}")
        submitted = st.form_submit_button(
            "✅ 提交并批改", type="primary", use_container_width=True
        )

    if not submitted:
        return None

    if not confirmed:
        st.warning("请先勾选「我确认提交答案」")
        return None

    missing = [q.question_id for q in questions if not (answers.get(q.question_id) or "").strip()]
    if missing:
        st.warning(f"还有 {len(missing)} 题未作答，未作答的题会记 0 分。")

    return {qid: (value or "").strip() for qid, value in answers.items()}


__all__ = ["render_quiz"]
