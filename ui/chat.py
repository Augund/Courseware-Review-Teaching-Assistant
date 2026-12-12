"""主聊天页：消息流 + 阶段面板 + 输入框。

状态管理原则：
  * 长期数据全部在 Supabase，每次 rerun 重新读；
  * `st.session_state` 只存 UI 选择（当前会话、上传去重签名、提交防抖标记）；
  * 不缓存 CrewAI Flow / Agent 实例，避免多标签页共享可变状态。
"""

from __future__ import annotations

import logging

import streamlit as st

from agents.crewai_runtime import get_llm_config
from auth.models import OwnerContext
from models.flow_state import ReviewFlowState, ReviewStage
from services import chat_service, file_service
from services.review_service import ReviewService, StageError
from ui.components import (
    STAGE_HINTS,
    fmt_dt,
    outline_to_markdown,
    report_to_markdown,
    stage_label,
)
from ui.outline_view import render_outline
from ui.quiz_view import render_quiz
from ui.report_view import render_report
from ui.sidebar import render_sidebar

logger = logging.getLogger(__name__)

_UPLOAD_SIG_KEY = "_last_upload_sig"
_ASK_MODE_KEY = "ask_mode"

_RETAKE_PATTERNS = ("重新出题", "再来一套", "再出一套", "another quiz", "new quiz", "重新测验")
_WEAK_PATTERNS = ("错题", "薄弱", "review my mistakes", "重练", "再练错题", "只练错")


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------
def render_chat_page(ctx: OwnerContext) -> None:
    session_id = render_sidebar(ctx)
    if not session_id:
        _render_empty_state()
        return

    session = _load_session(ctx, session_id)
    if session is None:
        _render_empty_state()
        return

    _render_header(session)
    _render_uploader(ctx, session_id)

    review = _load_review(ctx, session_id)
    messages = _load_messages(ctx, session_id)
    _render_messages(messages)

    if review is None:
        _render_no_review_hint()
    else:
        _render_stage(ctx, session_id, review)

    _render_input(ctx, session_id, review, messages)


# ---------------------------------------------------------------------------
# 顶部
# ---------------------------------------------------------------------------
def _render_header(session: dict) -> None:
    st.markdown(f"### 💬 {session['title']}")
    st.caption(f"创建于 {fmt_dt(session.get('created_at'))} · 更新于 {fmt_dt(session.get('updated_at'))}")


def _render_uploader(ctx: OwnerContext, session_id: str) -> None:
    with st.expander("📤 上传课件（PDF / DOCX / PPTX / TXT / MD）", expanded=False):
        uploaded = st.file_uploader(
            "选择课件文件",
            type=["pdf", "docx", "pptx", "txt", "md"],
            key=f"uploader_{session_id}",
            label_visibility="collapsed",
        )
        st.caption("文件会上传到 Supabase 私有存储，不会保存在 Streamlit 本地磁盘。")
        if uploaded is not None:
            _handle_upload(ctx, session_id, uploaded)


# ---------------------------------------------------------------------------
# 消息
# ---------------------------------------------------------------------------
def _render_messages(messages: list[dict]) -> None:
    if not messages:
        st.info("还没有消息。上传一份课件，或直接在下面提问。")
        return

    for message in messages:
        role = message.get("role", "assistant")
        if role not in ("user", "assistant"):
            continue
        avatar = "🧑‍🎓" if role == "user" else "🤖"
        with st.chat_message(role, avatar=avatar):
            st.markdown(message.get("content") or "")
            _render_message_badge(message)


def _render_message_badge(message: dict) -> None:
    kind = message.get("message_type") or "text"
    labels = {
        "outline": "📘 大纲",
        "quiz": "📝 试卷",
        "grading": "📊 批改",
        "system_event": "⚙️ 系统",
    }
    if kind in labels:
        st.caption(f"{labels[kind]} · {fmt_dt(message.get('created_at'))}")


# ---------------------------------------------------------------------------
# 阶段面板
# ---------------------------------------------------------------------------
def _render_stage(ctx: OwnerContext, session_id: str, review: ReviewFlowState) -> None:
    stage = review.current_stage
    review_id = review.review_id or ""

    st.caption(f"当前阶段：{stage_label(stage)}")

    if stage is ReviewStage.AWAITING_OUTLINE_CONFIRM and review.course_outline is not None:
        action = render_outline(review.course_outline, review_id=review_id)
        if action == "start_quiz":
            _do_start_quiz(ctx, session_id, review)
        elif action == "ask":
            st.info("你可以在下面的输入框里继续提问，随时点「开始测验」即可。")

    elif stage is ReviewStage.AWAITING_ANSWERS and review.public_exam is not None:
        answers = render_quiz(
            review.exam_questions,
            review_id=review_id,
            total_marks=review.public_exam.total_marks,
        )
        if answers is not None:
            _submit_and_grade(ctx, session_id, review, answers)

    elif stage in (ReviewStage.RECOMMENDATION, ReviewStage.COMPLETED):
        if review.grading_results is not None:
            action = render_report(review.grading_results, review_id=review_id)
            if action == "retake":
                _do_retake(ctx, session_id, review, weak=False)
            elif action == "retake_weak":
                _do_retake(ctx, session_id, review, weak=True)

    elif stage is ReviewStage.FAILED:
        st.error(review.error or "流程中断了，请重新上传课件或新建会话。")

    else:
        st.info(STAGE_HINTS.get(stage.value, "处理中，请稍候…"))


def _render_no_review_hint() -> None:
    st.markdown(
        "#### 开始复习\n"
        "1. 在「上传课件」里选一份文件\n"
        "2. AI 会先整理大纲，你确认后再开始测验\n"
        "3. 答完提交即可看到批改与薄弱知识点"
    )


# ---------------------------------------------------------------------------
# 上传
# ---------------------------------------------------------------------------
def _handle_upload(ctx: OwnerContext, session_id: str, uploaded) -> None:
    signature = f"{uploaded.name}::{getattr(uploaded, 'size', 0)}"
    if st.session_state.get(_UPLOAD_SIG_KEY) == signature:
        return
    st.session_state[_UPLOAD_SIG_KEY] = signature

    try:
        data = uploaded.getvalue()
    except Exception as exc:  # noqa: BLE001
        st.error(f"读取上传文件失败：{exc}")
        return

    service = ReviewService()
    try:
        with st.status("正在上传并解析课件…", expanded=True) as status:
            record = file_service.upload_courseware(ctx, session_id, uploaded.name, data)
            status.write(f"已保存：{record['original_filename']}")

            state = service.start(ctx, session_id)
            status.write("已创建本次复习")

            state = service.attach_file(ctx, state, record["id"])
            status.write(f"已抽取文本：{len(state.extracted_text)} 字符")

            chat_service.try_add_message(
                ctx, session_id, "user", f"📎 上传课件：{record['original_filename']}"
            )

            if not get_llm_config().is_ready:
                status.update(label="课件已保存，但未配置模型", state="error")
                st.error(
                    "课件已保存，但还没有配置模型，无法生成大纲。"
                    "请在 Secrets 里设置 OPENAI_API_KEY / OPENAI_MODEL。"
                )
                return

            status.write("正在生成大纲…")
            state = service.generate_outline(ctx, state)
            status.update(label="大纲已生成", state="complete")

        if state.course_outline is not None:
            chat_service.try_add_message(
                ctx, session_id, "assistant", outline_to_markdown(state.course_outline), "outline"
            )
        chat_service.try_add_message(
            ctx, session_id, "assistant", "大纲已生成，确认是否符合预期；确认后我来出题。"
        )
        st.rerun()

    except Exception as exc:  # noqa: BLE001
        logger.exception("课件处理失败")
        st.error(f"课件处理失败：{exc}")


# ---------------------------------------------------------------------------
# 动作
# ---------------------------------------------------------------------------
def _do_start_quiz(ctx: OwnerContext, session_id: str, review: ReviewFlowState) -> None:
    service = ReviewService()
    try:
        with st.status("正在出题…", expanded=False) as status:
            service.confirm_outline(ctx, review, confirmed=True)
            state = service.generate_exam(ctx, review)
            status.update(label="试卷已生成", state="complete")
    except Exception as exc:  # noqa: BLE001
        logger.exception("出题失败")
        st.error(f"出题失败：{exc}")
        return

    chat_service.try_add_message(
        ctx,
        session_id,
        "assistant",
        f"试卷已生成，共 {len(state.exam_questions)} 题，请作答。",
        "quiz",
    )
    st.rerun()


def _submit_and_grade(
    ctx: OwnerContext,
    session_id: str,
    review: ReviewFlowState,
    answers: dict[str, str],
) -> None:
    review_id = review.review_id or ""
    busy_key = f"_grading_{review_id}"
    if st.session_state.get(busy_key):
        st.warning("正在批改，请稍候，不要重复提交。")
        return

    st.session_state[busy_key] = True
    service = ReviewService()
    try:
        with st.status("正在批改…", expanded=False) as status:
            state = service.submit_answers(ctx, review, answers)
            status.write("答案已保存，正在批改")
            state = service.grade(ctx, state)
            status.write("正在生成复习建议")
            state = service.recommend(ctx, state)
            status.update(label="批改完成", state="complete")
    except StageError as exc:
        st.warning(str(exc))
        return
    except Exception as exc:  # noqa: BLE001
        logger.exception("批改失败")
        st.error(f"批改失败：{exc}")
        return
    finally:
        st.session_state.pop(busy_key, None)

    chat_service.try_add_message(ctx, session_id, "user", "✅ 已提交答案")
    if state.grading_results is not None:
        chat_service.try_add_message(
            ctx, session_id, "assistant", report_to_markdown(state.grading_results), "grading"
        )
    st.rerun()


def _do_retake(
    ctx: OwnerContext,
    session_id: str,
    review: ReviewFlowState,
    *,
    weak: bool,
) -> None:
    service = ReviewService()
    try:
        with st.status("正在重新出题…", expanded=False) as status:
            state = (
                service.retake_weak(ctx, review) if weak else service.retake(ctx, review)
            )
            status.update(label="新试卷已生成", state="complete")
    except StageError as exc:
        st.warning(str(exc))
        return
    except Exception as exc:  # noqa: BLE001
        logger.exception("重新出题失败")
        st.error(f"重新出题失败：{exc}")
        return

    label = "错题重练" if weak else "新一轮测验"
    chat_service.try_add_message(
        ctx,
        session_id,
        "assistant",
        f"已生成{label}，共 {len(state.exam_questions)} 题。",
        "quiz",
    )
    st.rerun()


# ---------------------------------------------------------------------------
# 输入
# ---------------------------------------------------------------------------
def _render_input(
    ctx: OwnerContext,
    session_id: str,
    review: ReviewFlowState | None,
    messages: list[dict],
) -> None:
    prompt = st.chat_input("继续提问，比如「解释第二章」「再举个例子」")
    if not prompt:
        return

    chat_service.try_add_message(ctx, session_id, "user", prompt)
    lower = prompt.lower()

    try:
        if review is not None and any(k in lower for k in _RETAKE_PATTERNS):
            _do_retake(ctx, session_id, review, weak=False)
            return
        if review is not None and any(k in lower for k in _WEAK_PATTERNS):
            _do_retake(ctx, session_id, review, weak=True)
            return
        _answer_question(ctx, session_id, review, prompt, messages)
    except Exception as exc:  # noqa: BLE001
        logger.exception("对话处理失败")
        st.error(f"处理失败：{exc}")


def _answer_question(
    ctx: OwnerContext,
    session_id: str,
    review: ReviewFlowState | None,
    prompt: str,
    messages: list[dict],
) -> None:
    course_text = _course_text(ctx, session_id, review)
    if not course_text:
        st.info("当前会话还没有课件，先上传一份再提问。")
        return

    from agents.qa_teacher import QATeacher

    with st.spinner("正在思考…"):
        answer = QATeacher().answer(prompt, course_text, history=messages)

    chat_service.try_add_message(ctx, session_id, "assistant", answer)
    st.rerun()


def _course_text(
    ctx: OwnerContext,
    session_id: str,
    review: ReviewFlowState | None,
) -> str:
    """取本轮答疑的上下文：优先本次复习的课件文本，否则用该会话最新课件。"""
    if review is not None and review.extracted_text.strip():
        return review.extracted_text
    try:
        files = file_service.list_courseware(ctx, session_id=session_id, limit=10)
    except Exception:  # noqa: BLE001
        return ""
    for row in files:
        text = (row.get("extracted_text") or "").strip()
        if text:
            return text
    return ""


# ---------------------------------------------------------------------------
# 数据读取（失败时降级，不白屏）
# ---------------------------------------------------------------------------
def _load_session(ctx: OwnerContext, session_id: str) -> dict | None:
    try:
        return chat_service.get_session(ctx, session_id)
    except Exception as exc:  # noqa: BLE001
        st.error(f"读取会话失败：{exc}")
        return None


def _load_review(ctx: OwnerContext, session_id: str) -> ReviewFlowState | None:
    try:
        return ReviewService().find_latest_for_session(ctx, session_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("恢复复习状态失败：%s", exc)
        st.warning(f"复习状态读取失败（不影响聊天）：{exc}")
        return None


def _load_messages(ctx: OwnerContext, session_id: str) -> list[dict]:
    try:
        return chat_service.list_messages(ctx, session_id, limit=100)
    except Exception as exc:  # noqa: BLE001
        st.error(f"读取消息失败：{exc}")
        return []


def _render_empty_state() -> None:
    st.markdown("## 🎓 欢迎使用 AI 复习助教")
    st.markdown(
        "在左侧点 **「➕ 新建复习会话」** 创建会话，然后上传一份课件。\n\n"
        "- 支持 PDF / DOCX / PPTX / TXT / MD\n"
        "- 大纲、试卷、批改结果都会保存到云端，手机和电脑看到的是同一份\n"
    )


__all__ = ["render_chat_page"]
