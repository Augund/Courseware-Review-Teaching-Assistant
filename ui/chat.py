"""Main chat page: message stream + stage panel + input box.

State management principles:
  * Long-lived data all lives in Supabase and is re-read on every rerun;
  * `st.session_state` holds only UI choices (current session, upload dedup signature, submit debounce flag);
  * CrewAI Flow / Agent instances are not cached, avoiding shared mutable state across tabs.
"""

from __future__ import annotations

import logging

import streamlit as st

from agents.crewai_runtime import get_llm_config
from auth.models import OwnerContext
from models.flow_state import ReviewFlowState, ReviewStage
from services import chat_service, file_service
from services.review_service import ReviewService, StageError, to_public_report
from services.storage_quota_service import format_bytes
from ui.components import (
    STAGE_HINTS,
    build_question_review_rows,
    fmt_dt,
    format_attempt_label,
    outline_to_markdown,
    render_courseware_picker_card,
    render_question_review,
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
_VIEW_ATTEMPT_KEY = "_view_attempt_id"
_UPLOAD_HINT_KEY = "_upload_hint_session"
_UPLOAD_OPEN_KEY = "_upload_open_session"
_STARTING_KEY = "_starting"

_RETAKE_PATTERNS = ("another quiz", "new quiz", "retake", "regenerate")
_WEAK_PATTERNS = ("mistakes", "weak points", "practice mistakes", "retry wrong")


# ---------------------------------------------------------------------------
# Entry point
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
    # On a normal run the previous start finished (or failed and already cleared the flag);
    # a leftover flag is cleared here so it can never block a later start.
    st.session_state.pop(f"{_STARTING_KEY}_{session_id}", None)

    review = _load_review(ctx, session_id)
    messages = _load_messages(ctx, session_id)
    _render_messages(messages)

    if not _render_stage(ctx, session_id, review):
        # The stage panel handled this run's action: stop here so the controls below do not
        # render stale state; the action itself triggers a rerun once the flow has advanced.
        return

    # The uploader sits below the stage panel: when a file is picked, the handler saves it,
    # binds it to this conversation and reruns immediately, so the freshly bound courseware
    # (and its Start button) shows up in the stage panel without stale controls in between.
    _render_uploader(ctx, session_id)

    _render_input(ctx, session_id, review, messages)


# ---------------------------------------------------------------------------
# Header
# ---------------------------------------------------------------------------
def _render_header(session: dict) -> None:
    st.markdown(f"### 💬 {session['title']}")
    st.caption(f"Created {fmt_dt(session.get('created_at'))} · Updated {fmt_dt(session.get('updated_at'))}")


def _render_uploader(ctx: OwnerContext, session_id: str) -> None:
    hint = st.session_state.pop(_UPLOAD_HINT_KEY, None) == session_id
    expanded = hint or bool(st.session_state.get(_UPLOAD_OPEN_KEY) == session_id)
    with st.expander("📤 Upload courseware (PDF / DOCX / PPTX / TXT / MD)", expanded=expanded):
        if hint:
            st.info("Choose a courseware file here; once it is saved, it is linked to this conversation and ready to start.")
        keep_open = bool(st.session_state.get(_UPLOAD_OPEN_KEY) == session_id)
        if keep_open and st.button("Close upload area", key=f"upload_close_{session_id}"):
            st.session_state.pop(_UPLOAD_OPEN_KEY, None)
            st.rerun()
            return
        uploaded = st.file_uploader(
            "Choose a courseware file",
            type=["pdf", "docx", "pptx", "txt", "md"],
            key=f"uploader_{session_id}",
            label_visibility="collapsed",
        )
        st.caption("Files are uploaded to private Supabase storage and are not saved on the local Streamlit disk.")
        if uploaded is not None:
            _render_pending_file_info(uploaded)
            # Only save the file here. Generating the outline / quiz is started by the
            # user from the Start button in the chat area ("上传课件后手动开始").
            _handle_upload(ctx, session_id, uploaded)


def _render_pending_file_info(uploaded) -> None:
    """Show the pending file's size and whether it fits (writes no data)."""
    size = int(getattr(uploaded, "size", 0) or 0)
    if size <= 0:
        try:
            size = len(uploaded.getvalue())
        except Exception:  # noqa: BLE001
            size = 0
    if size <= 0:
        return

    st.caption(f"📦 Pending upload: {uploaded.name} · {format_bytes(size)}")
    try:
        message = file_service.check_upload_size(size)
    except Exception as exc:  # noqa: BLE001
        logger.debug("Pre-upload space check failed: %s", exc)
        return
    if message:
        st.error(message)
    else:
        st.caption("Space check passed ✅")


# ---------------------------------------------------------------------------
# Messages
# ---------------------------------------------------------------------------
def _render_messages(messages: list[dict]) -> None:
    if not messages:
        st.info("No messages yet. Upload a courseware file, then click '▶️ Start', or ask a question below.")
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
        "outline": "📘 Outline",
        "quiz": "📝 Quiz",
        "grading": "📊 Grading",
        "system_event": "⚙️ System",
    }
    if kind in labels:
        st.caption(f"{labels[kind]} · {fmt_dt(message.get('created_at'))}")


# ---------------------------------------------------------------------------
# Stage panel
# ---------------------------------------------------------------------------
def _render_stage(
    ctx: OwnerContext,
    session_id: str,
    review: ReviewFlowState | None,
) -> bool:
    """Render the stage panel.

    Returns False when this run handled an explicit user action (start / quiz / grade / retake)
    and the caller must not render anything below it; True otherwise.
    """
    if review is None or _needs_courseware(review):
        # No courseware is bound to this conversation yet: show the "use uploaded courseware"
        # card instead of a stale "processing" hint. Once bound, the card disappears (and it
        # stays gone after a refresh, because the binding is persisted on the review record).
        return _render_courseware_card(ctx, session_id, review)

    stage = review.current_stage
    review_id = review.review_id or ""

    st.caption(f"Current stage: {stage_label(stage)}")

    # The history-quiz entry is at the top: retakes create new records, so old papers must be reopenable
    _render_attempt_picker(ctx, session_id, review)

    if stage in (ReviewStage.IDLE, ReviewStage.OUTLINE, ReviewStage.EXAM):
        # The coarse stages are only passed through transiently or while a step failed /
        # the key was missing. They are not "processing": show an explicit way to continue.
        return _render_start_controls(ctx, session_id, review)

    if stage is ReviewStage.AWAITING_OUTLINE_CONFIRM and review.course_outline is not None:
        action = render_outline(review.course_outline, review_id=review_id)
        if action == "start_quiz":
            _do_start_quiz(ctx, session_id, review)
            return False
        if action == "ask":
            st.info("You can keep asking questions in the input below, and click 'Start quiz' anytime.")

    elif stage is ReviewStage.AWAITING_OUTLINE_CONFIRM:
        # Marked "awaiting outline" but the outline snapshot is missing: let the user (re)generate it.
        return _render_start_controls(ctx, session_id, review)

    elif stage is ReviewStage.AWAITING_ANSWERS and review.public_exam is not None:
        answers = render_quiz(
            review.exam_questions,
            review_id=review_id,
            total_marks=review.public_exam.total_marks,
        )
        if answers is not None:
            _submit_and_grade(ctx, session_id, review, answers)
            return False

    elif stage is ReviewStage.AWAITING_ANSWERS:
        # Answers already exist for an exam whose snapshot is missing: offer grading instead of hanging.
        st.warning("The quiz questions could not be loaded for this record.")
        if _has_submitted_answers(review):
            col1, col2 = st.columns(2)
            if col1.button("📊 Grade submitted answers", key=f"grade_pending_{review_id}", type="primary", use_container_width=True):
                _do_grade_and_recommend(ctx, session_id, review)
                return False
            if col2.button("🔁 Generate a new quiz", key=f"new_quiz_{review_id}", use_container_width=True):
                _do_retake(ctx, session_id, review, weak=False)
                return False
        else:
            if st.button("🔁 Generate a new quiz", key=f"new_quiz_{review_id}", type="primary", use_container_width=True):
                _do_retake(ctx, session_id, review, weak=False)
                return False

    elif stage is ReviewStage.GRADING:
        can_grade = _has_submitted_answers(review)
        if can_grade:
            _render_grading_or_failed(ctx, review)
            # Not "waiting" for anything: the grade step only runs when triggered from here.
            if st.button("📊 Finish grading answers", key=f"grade_continue_{review_id}", type="primary", use_container_width=True):
                _do_grade_and_recommend(ctx, session_id, review)
                return False
        else:
            st.info("No answers have been submitted for this quiz yet.")
            if st.button("🔁 Generate a new quiz", key=f"new_quiz_{review_id}", type="primary", use_container_width=True):
                _do_retake(ctx, session_id, review, weak=False)
                return False

    elif stage is ReviewStage.RECOMMENDATION:
        if review.public_exam is not None:
            render_report(
                to_public_report(review),
                review_id=review_id,
                answers=review.user_answers,
                read_only_reason="Results shown; study recommendations have not been generated yet.",
            )
        elif review.grading_results is not None:
            render_report(review.grading_results, review_id=review_id)
        if st.button("📚 Finish results", key=f"finish_results_{review_id}", type="primary", use_container_width=True):
            _do_recommend(ctx, session_id, review)
            return False

    elif stage is ReviewStage.COMPLETED:
        if review.public_exam is not None:
            action = render_report(
                to_public_report(review),
                review_id=review_id,
                answers=review.user_answers,
            )
            if action == "retake":
                _do_retake(ctx, session_id, review, weak=False)
                return False
            if action == "retake_weak":
                _do_retake(ctx, session_id, review, weak=True)
                return False
        elif review.grading_results is not None:
            # Fallback: still show the score when a legacy record lacks the public exam snapshot
            render_report(review.grading_results, review_id=review_id)
        else:
            st.warning("This review record has no quiz data.")
            if st.button("🔁 Generate a new quiz", key=f"new_quiz_{review_id}", type="primary", use_container_width=True):
                _do_retake(ctx, session_id, review, weak=False)
                return False

    elif stage is ReviewStage.FAILED:
        st.error(review.error or "The flow was interrupted. Please upload the courseware again or create a new session.")
        if review.public_exam is not None:
            with st.expander("View this quiz's questions and submitted answers", expanded=False):
                render_report(
                    to_public_report(review),
                    review_id=review_id,
                    answers=review.user_answers,
                    read_only_reason="This review was interrupted; the following is a read-only recap.",
                )

    else:
        st.info(STAGE_HINTS.get(stage.value, "Upload a courseware file to get started."))

    return True


def _needs_courseware(review: ReviewFlowState) -> bool:
    """Whether the conversation has no courseware bound yet (the picker card's trigger).

    Hard condition: no `file_id` on the review record. Stage is only used as a guard so a
    mid-flow review whose snapshot lost its `file_id` is never pushed back to the picker:
    only the initial stages (nothing generated yet) show the card.
    """
    if review.file_id:
        return False
    return review.course_outline is None and review.public_exam is None


def _render_courseware_card(
    ctx: OwnerContext,
    session_id: str,
    review: ReviewFlowState | None,
) -> bool:
    """Render the "use uploaded courseware" card and handle the user's pick.

    Returns False when the primary button was clicked (binding + starting is running).
    """
    try:
        items = file_service.list_available_courseware(ctx)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Failed to load the uploaded courseware list: %s", exc)
        st.error(f"Failed to load the uploaded courseware: {exc}")
        return True

    count = review.exam_settings.question_count if review is not None else 5
    ready = _llm_ready()
    choice = render_courseware_picker_card(
        items,
        session_id=session_id,
        question_count=count,
        llm_ready=ready,
    )
    if not choice:
        return True
    if choice.get("open_upload"):
        # The upload area ("📤 Upload courseware") sits right below the chat; no drag & drop.
        # The expander is opened on the next run via its `expanded` state and stays open.
        st.session_state[_UPLOAD_HINT_KEY] = session_id
        st.session_state[_UPLOAD_OPEN_KEY] = session_id
        st.rerun()
        return False
    if choice.get("file_id"):
        _do_start_with_files(ctx, session_id, choice["file_id"], bind_only=bool(choice.get("bind_only")))
        return False
    return True


def _has_submitted_answers(review: ReviewFlowState) -> bool:
    return bool(review.user_answers) and (review.public_exam is not None or review.internal_exam_data is not None)


def _llm_ready() -> bool:
    return bool(get_llm_config().is_ready)


def _render_llm_setup_prompt(label: str) -> None:
    """Shown when a model step is requested but no API key / model is configured.

    No state is changed here: once the key is configured, the same button can simply be clicked again.
    """
    st.error(
        f"{label} needs a model, but no model is configured yet. "
        "Please set OPENAI_API_KEY / OPENAI_MODEL (OPENAI_BASE_URL optional) in Streamlit Secrets, "
        "then click the button again."
    )
    st.info("Your courseware and progress are saved — nothing was lost.")


def _render_start_controls(
    ctx: OwnerContext,
    session_id: str,
    review: ReviewFlowState,
) -> bool:
    """Manual trigger for the pending part of the flow (idle / outline / exam stages).

    The upload only saves the courseware; the outline and the quiz are generated only after
    the user clicks the Start button. With the default settings the quiz has 5 questions.
    Returns False when the button was clicked (the action is being executed).
    """
    review_id = review.review_id or ""
    stage = review.current_stage

    if stage is ReviewStage.EXAM and review.course_outline is not None:
        count = review.exam_settings.question_count
        st.info(
            f"The outline is confirmed, but the quiz has not been generated yet. "
            f"Click the button to generate {count} questions."
        )
        ready = _llm_ready()
        clicked = st.button(
            f"▶️ Start: generate quiz ({count} questions)",
            key=f"start_flow_{review_id}",
            type="primary",
            use_container_width=True,
            disabled=not ready,
        )
        if not ready:
            _render_llm_setup_prompt("Generating the quiz")
            return True
        if clicked:
            _do_start_flow(ctx, session_id, review)
            return False
        return True

    if stage in (ReviewStage.IDLE, ReviewStage.OUTLINE) and review.course_outline is None:
        if review.file_id:
            filename = review.source_filename or "the uploaded courseware"
            st.info(
                f"📎 {filename} is saved. Click the button to start: the outline will be generated first, "
                f"then the quiz ({review.exam_settings.question_count} questions)."
            )
        elif stage is ReviewStage.OUTLINE:
            st.info("The courseware text has not been extracted yet. Click the button to retry.")
        else:
            st.info("Upload a courseware file, then click the button below to start.")

        ready = _llm_ready()
        clicked = st.button(
            "▶️ Start: generate outline & quiz",
            key=f"start_flow_{review_id}",
            type="primary",
            use_container_width=True,
            disabled=not ready,
        )
        if not ready:
            _render_llm_setup_prompt("Generating the outline")
            return True
        if clicked:
            _do_start_flow(ctx, session_id, review)
            return False
        return True

    # Awaiting outline confirmation without a usable snapshot: the outline text is gone.
    st.warning("The saved outline could not be loaded for this record.")
    if st.button("🔁 Regenerate outline & quiz", key=f"start_flow_{review_id}", type="primary", use_container_width=True):
        _do_start_flow(ctx, session_id, review)
        return False
    return True


def _render_grading_or_failed(ctx: OwnerContext, review: ReviewFlowState) -> None:
    """Submitted but not yet graded: still show the full original questions and user answers (read-only).

    This is the key branch for "questions should not disappear as the stage changes"; a grading failure never loses questions.
    """
    st.info("Answers submitted — the questions are shown below; grading continues from the button below.")
    if review.public_exam is None:
        _render_submitted_answers(review.user_answers)
        return

    st.markdown("### 📄 This quiz's questions (read-only)")
    st.caption("Answers submitted. Standard answers and grading rubrics are hidden until grading completes.")
    render_question_review(
        build_question_review_rows(
            review.public_exam.to_public_dict(), review.user_answers, {}
        ),
        show_answers=False,
    )


def _render_submitted_answers(answers: dict[str, str]) -> None:
    """Minimal fallback when there is no exam snapshot: list only the submitted answers."""
    if not answers:
        return
    with st.expander("Submitted answers", expanded=False):
        for question_id, answer in answers.items():
            st.markdown(f"- `{question_id}`: {answer or '(Unanswered)'}")


# ---------------------------------------------------------------------------
# Quiz history
# ---------------------------------------------------------------------------
def _render_attempt_picker(
    ctx: OwnerContext,
    session_id: str,
    review: ReviewFlowState,
) -> None:
    """History quiz dropdown: view any quiz ever generated (read-only)."""
    attempts = _load_attempts(ctx, session_id)
    if not attempts:
        st.session_state.pop(_VIEW_ATTEMPT_KEY, None)
        return

    options = [item["review_id"] for item in attempts]
    labels = {item["review_id"]: format_attempt_label(item) for item in attempts}
    latest_id = attempts[0]["review_id"]

    if len(attempts) == 1 and options[0] == review.review_id:
        return  # No history quizzes yet; do not take up space

    remembered = st.session_state.get(_VIEW_ATTEMPT_KEY)
    index = options.index(remembered) if remembered in options else 0
    chosen = st.selectbox(
        f"🧭 Quiz history for this session ({len(attempts)} attempts)",
        options=options,
        index=index,
        format_func=lambda rid: labels.get(rid, rid),
        key=f"attempt_picker_{session_id}",
    )
    if chosen is None:
        return
    st.session_state[_VIEW_ATTEMPT_KEY] = chosen

    if chosen == latest_id:
        if len(attempts) > 1:
            st.caption("Showing the latest quiz; select another item to review an old paper.")
        return

    previous = _load_attempt(ctx, chosen)
    if previous is None:
        return

    st.markdown("### 🕘 Historical quiz (read-only)")
    st.caption(
        f"{labels.get(chosen, chosen)} · Stage: {stage_label(previous.current_stage)}"
        " · This view does not advance the current flow"
    )
    if previous.public_exam is not None:
        render_report(
            to_public_report(previous),
            review_id=chosen,
            answers=previous.user_answers,
            read_only_reason="Historical quizzes are read-only; return to the latest quiz to practice again.",
        )
    elif previous.grading_results is not None:
        render_report(previous.grading_results, review_id=chosen)


# ---------------------------------------------------------------------------
# Upload (save only — starting the flow is a separate manual step)
# ---------------------------------------------------------------------------
def _pending_draft(ctx: OwnerContext, session_id: str) -> ReviewFlowState | None:
    """The session's latest review, if it has NO courseware and NO outline yet (a free draft).

    Reused so a second upload or the "use uploaded courseware" card never leaves a stray
    empty review record behind. A review that already bound a courseware is not a draft.
    """
    review = _load_review(ctx, session_id)
    if review is None or review.course_outline is not None or review.file_id is not None:
        return None
    return review


def _handle_upload(ctx: OwnerContext, session_id: str, uploaded) -> None:
    signature = f"{uploaded.name}::{getattr(uploaded, 'size', 0)}"
    if st.session_state.get(_UPLOAD_SIG_KEY) == signature:
        return
    st.session_state[_UPLOAD_SIG_KEY] = signature

    try:
        data = uploaded.getvalue()
    except Exception as exc:  # noqa: BLE001
        st.error(f"Failed to read the uploaded file: {exc}")
        return

    # Check first before uploading: reject outright if over 50 MB or the remaining project space is insufficient, without touching Storage
    preflight = file_service.check_upload_size(len(data))
    if preflight:
        st.error(preflight)
        return

    service = ReviewService()
    try:
        with st.status("Uploading and extracting courseware…", expanded=True) as status:
            record = file_service.upload_courseware(ctx, session_id, uploaded.name, data)
            status.write(f"Saved: {record['original_filename']}")

            # A courseware uploaded before Start was clicked stays "pending": the user may
            # upload a different file before starting, so reuse that draft instead of
            # leaving an empty review record behind.
            draft = _pending_draft(ctx, session_id)
            state = draft or service.start(ctx, session_id)

            state = service.attach_file(ctx, state, record["id"])
            status.write(f"Text extracted: {len(state.extracted_text)} characters")

            chat_service.try_add_message(
                ctx, session_id, "user", f"📎 Uploaded courseware: {record['original_filename']}"
            )
            chat_service.try_add_message(
                ctx,
                session_id,
                "assistant",
                "Courseware saved and linked to this conversation. "
                "Click **▶️ Start** in the chat above to generate the outline and the quiz.",
                "system_event",
            )
            status.update(label="Courseware saved — ready to start", state="complete")

        # A file was just saved and linked to this conversation: the upload area no longer needs
        # to stay open, and the rerun shows the bound courseware with its Start button.
        st.session_state.pop(_UPLOAD_OPEN_KEY, None)
        st.rerun()

    except Exception as exc:  # noqa: BLE001
        logger.exception("Courseware upload failed")
        message = str(exc)
        if "Not enough" in message or "exceeds" in message or "too large" in message:
            st.error(f"Courseware could not be saved: {message}")
        else:
            st.error(f"Courseware processing failed: {message}")


# ---------------------------------------------------------------------------
# Actions
# ---------------------------------------------------------------------------
def _ensure_attached_text(
    service: ReviewService,
    ctx: OwnerContext,
    review: ReviewFlowState,
) -> ReviewFlowState | None:
    """Make sure the bound courseware's text is available before generating an outline.

    * With `file_id` but no text (extraction failed last time): retry `attach_file`;
    * Without `file_id` (a legacy record): look up the session's latest uploaded courseware
      and bind it (ownership-checked inside `attach_file`).
    Returns the updated state, or None (with a visible message) when there is nothing to use.
    """
    file_id = review.file_id
    if not file_id:
        try:
            rows = file_service.list_available_courseware(ctx, session_id=review.session_id or None)
        except Exception as exc:  # noqa: BLE001
            st.error(f"Failed to load the uploaded courseware: {exc}")
            return None
        file_id = rows[0]["id"] if rows else None
        if not file_id:
            st.warning(
                "No courseware is linked to this conversation yet. Pick your uploaded courseware in the card above."
            )
            return None
    try:
        with st.status("Extracting courseware…", expanded=False) as status:
            target = service.attach_file(ctx, review, file_id)
            status.write(f"Text extracted: {len(target.extracted_text)} characters")
            status.update(label="Courseware extracted", state="complete")
        return target
    except Exception as exc:  # noqa: BLE001
        logger.exception("Courseware text extraction failed")
        st.error(f"Could not read the courseware text: {exc}")
        return None


def _do_start_flow(ctx: OwnerContext, session_id: str, review: ReviewFlowState) -> None:
    """Run the pending part of the flow: outline (if missing) → confirm → quiz.

    Only called from the Start button. With the default settings the quiz has 5 questions.
    Any failure leaves the state in a stage that still shows the Start button, so the
    user can simply click it again.
    """
    service = ReviewService()
    stage = review.current_stage
    try:
        if stage is ReviewStage.EXAM and review.course_outline is not None:
            with st.status("Generating quiz…", expanded=False) as status:
                state = service.generate_exam(ctx, review)
                status.update(label="Quiz generated", state="complete")
        elif stage in (ReviewStage.IDLE, ReviewStage.OUTLINE) and review.course_outline is None:
            target = review
            if not target.extracted_text.strip():
                target = _ensure_attached_text(service, ctx, review)
                if target is None:
                    return
            with st.status("Generating outline…", expanded=False) as status:
                state = service.generate_outline(ctx, target)
                status.update(label="Outline generated", state="complete")
            state = service.confirm_outline(ctx, state, confirmed=True)
            with st.status("Generating quiz…", expanded=False) as status:
                state = service.generate_exam(ctx, state)
                status.update(label="Quiz generated", state="complete")
        else:
            st.warning("Nothing to start in the current stage; please refresh the page.")
            return
    except Exception as exc:  # noqa: BLE001
        logger.exception("Starting the review flow failed")
        st.error(f"Failed to start: {exc}")
        return

    if state.course_outline is not None and state.public_exam is not None:
        chat_service.try_add_message(
            ctx, session_id, "assistant", outline_to_markdown(state.course_outline), "outline"
        )
        chat_service.try_add_message(
            ctx,
            session_id,
            "assistant",
            f"Outline generated and quiz created with {len(state.exam_questions)} questions. Please answer them.",
            "quiz",
        )
    st.rerun()


def _do_start_with_files(
    ctx: OwnerContext,
    session_id: str,
    file_id: str,
    *,
    bind_only: bool = False,
) -> None:
    """Bind the picked uploaded courseware to this session and (unless bind-only) start the review.

    1. `ReviewService.start_with_files` checks ownership of the file, reuses a pending draft
       review, attaches the file and saves — this always runs first, so the binding is persisted
       even when the model is not configured yet;
    2. Then the flow runs: outline → confirm → quiz (default 5 questions).
    A failure at any step leaves the state at a stage that shows the Start button, and a refresh
    shows the bound courseware (the picker card does not reappear).
    """
    busy_key = f"{_STARTING_KEY}_{session_id}"
    if st.session_state.get(busy_key):
        st.warning("Starting the review, please wait…")
        return
    st.session_state[busy_key] = True
    service = ReviewService()
    state: ReviewFlowState | None = None
    linked = False
    try:
        with st.status("Linking the courseware…", expanded=False) as status:
            state = service.start_with_files(ctx, session_id, [file_id])
            status.write(f"Linked: {state.source_filename or state.file_id}")
            chat_service.try_add_message(
                ctx,
                session_id,
                "user",
                f"📎 Linked courseware: {state.source_filename or state.file_id}",
            )
            status.update(label="Courseware linked", state="complete")
        linked = True

        # Without a model, stop here: the binding is already saved, and the Start button
        # (shown once the picker card is gone) continues after the key is configured.
        if bind_only or not _llm_ready():
            chat_service.try_add_message(
                ctx,
                session_id,
                "assistant",
                "Courseware linked. Configure the model key (OPENAI_API_KEY / OPENAI_MODEL), "
                "then click '▶️ Start' to generate the outline and the quiz.",
                "system_event",
            )
            # The busy flag is kept until the next run clears it (render_chat_page), so a
            # double click in the meantime cannot start twice.
            st.rerun()
        else:
            # Flow part: outline → confirm → quiz (default 5 questions).
            with st.status("Generating outline…", expanded=False) as status:
                state = service.generate_outline(ctx, state)
                status.update(label="Outline generated", state="complete")
            state = service.confirm_outline(ctx, state, confirmed=True)
            with st.status("Generating quiz…", expanded=False) as status:
                state = service.generate_exam(ctx, state)
                status.update(label="Quiz generated", state="complete")
    except Exception as exc:  # noqa: BLE001
        logger.exception("Starting the review with the picked courseware failed")
        if linked:
            # The courseware IS bound: the Start button on the next run continues from here.
            st.error(f"The courseware was linked, but starting failed: {exc}")
        else:
            st.error(f"Failed to link the courseware: {exc}")
        st.session_state.pop(busy_key, None)
        return

    chat_service.try_add_message(
        ctx, session_id, "assistant", outline_to_markdown(state.course_outline), "outline"
    )
    chat_service.try_add_message(
        ctx,
        session_id,
        "assistant",
        f"Quiz generated with {len(state.exam_questions)} questions. Please answer them.",
        "quiz",
    )
    st.rerun()


def _do_start_quiz(ctx: OwnerContext, session_id: str, review: ReviewFlowState) -> None:
    """Confirm the outline and generate the quiz (quiz stays at the configured question count)."""
    service = ReviewService()
    try:
        with st.status("Generating quiz…", expanded=False) as status:
            service.confirm_outline(ctx, review, confirmed=True)
            state = service.generate_exam(ctx, review)
            status.update(label="Quiz generated", state="complete")
    except Exception as exc:  # noqa: BLE001
        logger.exception("Quiz generation failed")
        st.error(f"Failed to generate the quiz: {exc}")
        return

    chat_service.try_add_message(
        ctx,
        session_id,
        "assistant",
        f"Quiz generated with {len(state.exam_questions)} questions. Please answer them.",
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
        st.warning("Grading in progress, please wait and do not submit twice.")
        return

    st.session_state[busy_key] = True
    service = ReviewService()
    try:
        with st.status("Grading…", expanded=False) as status:
            state = service.submit_answers(ctx, review, answers)
            status.write("Answers saved, grading")
            state = service.grade(ctx, state)
            status.write("Generating study recommendations")
            state = service.recommend(ctx, state)
            status.update(label="Grading complete", state="complete")
    except StageError as exc:
        st.warning(str(exc))
        return
    except Exception as exc:  # noqa: BLE001
        logger.exception("Grading failed")
        st.error(f"Grading failed: {exc}")
        return
    finally:
        st.session_state.pop(busy_key, None)

    chat_service.try_add_message(ctx, session_id, "user", "✅ Answers submitted")
    if state.grading_results is not None:
        chat_service.try_add_message(
            ctx, session_id, "assistant", report_to_markdown(state.grading_results), "grading"
        )
    st.rerun()


def _do_grade_and_recommend(ctx: OwnerContext, session_id: str, review: ReviewFlowState) -> None:
    """Grade answers submitted earlier (e.g. grading failed or was interrupted) and finish."""
    service = ReviewService()
    try:
        with st.status("Grading…", expanded=False) as status:
            state = review
            if state.current_stage is ReviewStage.AWAITING_ANSWERS:
                state = service.submit_answers(ctx, state, state.user_answers)
            state = service.grade(ctx, state)
            status.write("Generating study recommendations")
            if state.current_stage is ReviewStage.RECOMMENDATION:
                state = service.recommend(ctx, state)
            status.update(label="Grading complete", state="complete")
    except StageError as exc:
        st.warning(str(exc))
        return
    except Exception as exc:  # noqa: BLE001
        logger.exception("Grading failed")
        st.error(f"Grading failed: {exc}")
        return

    if state.grading_results is not None:
        chat_service.try_add_message(
            ctx, session_id, "assistant", report_to_markdown(state.grading_results), "grading"
        )
    st.rerun()


def _do_recommend(ctx: OwnerContext, session_id: str, review: ReviewFlowState) -> None:
    """Generate the study recommendations for an already graded review."""
    service = ReviewService()
    try:
        with st.status("Generating study recommendations…", expanded=False) as status:
            service.recommend(ctx, review)
            status.update(label="Grading complete", state="complete")
    except StageError as exc:
        st.warning(str(exc))
        return
    except Exception as exc:  # noqa: BLE001
        logger.exception("Failed to generate recommendations")
        st.error(f"Failed to generate recommendations: {exc}")
        return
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
        with st.status("Generating a new quiz (a new quiz record will be created)…", expanded=False) as status:
            # retake creates a new review record, keeping the old paper/answers/score intact
            state = (
                service.retake_weak(ctx, review) if weak else service.retake(ctx, review)
            )
            status.update(label="New quiz generated (the old quiz is archived and viewable in quiz history)", state="complete")
    except StageError as exc:
        st.warning(str(exc))
        return
    except Exception as exc:  # noqa: BLE001
        logger.exception("Quiz regeneration failed")
        st.error(f"Failed to generate a new quiz: {exc}")
        return

    st.session_state[_VIEW_ATTEMPT_KEY] = state.review_id
    label = "a mistake-practice quiz" if weak else "a new quiz"
    chat_service.try_add_message(
        ctx,
        session_id,
        "assistant",
        f"Generated {label} (attempt {state.attempt_no}) with {len(state.exam_questions)} questions. "
        "The previous paper is still kept and can be reviewed in 'Quiz history'.",
        "quiz",
    )
    st.rerun()


# ---------------------------------------------------------------------------
# Input
# ---------------------------------------------------------------------------
def _render_input(
    ctx: OwnerContext,
    session_id: str,
    review: ReviewFlowState | None,
    messages: list[dict],
) -> None:
    prompt = st.chat_input("Ask a follow-up, e.g. 'explain chapter 2' or 'give another example'")
    if not prompt:
        return

    chat_service.try_add_message(ctx, session_id, "user", prompt)
    lower = prompt.lower()

    # "Practice mistakes" takes priority over a plain retake; a plain retake only when a retake keyword matches.
    # ("regenerate" and "mistakes" may appear together; the decision must not depend on keyword order)
    wants_weak = any(k in lower for k in _WEAK_PATTERNS)
    wants_retake = any(k in lower for k in _RETAKE_PATTERNS)

    try:
        if review is not None and (wants_retake or wants_weak):
            # retake creates a new review and enters "awaiting answers"; the old state is no longer the latest record,
            # so it cannot be advanced further — refresh the page to pick up the new record.
            _do_retake(ctx, session_id, review, weak=wants_weak)
            return
        _answer_question(ctx, session_id, review, prompt, messages)
    except Exception as exc:  # noqa: BLE001
        logger.exception("Chat handling failed")
        st.error(f"Processing failed: {exc}")


def _answer_question(
    ctx: OwnerContext,
    session_id: str,
    review: ReviewFlowState | None,
    prompt: str,
    messages: list[dict],
) -> None:
    course_text = _course_text(ctx, session_id, review)
    if not course_text:
        st.info("This session has no courseware yet; upload a file before asking.")
        return

    from agents.qa_teacher import QATeacher

    with st.spinner("Thinking…"):
        answer = QATeacher().answer(prompt, course_text, history=messages)

    chat_service.try_add_message(ctx, session_id, "assistant", answer)
    st.rerun()


def _course_text(
    ctx: OwnerContext,
    session_id: str,
    review: ReviewFlowState | None,
) -> str:
    """Get the context for this round of Q&A: prefer this review's courseware text, otherwise the session's latest courseware."""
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
# Data loading (degrade on failure instead of a blank screen)
# ---------------------------------------------------------------------------
def _load_session(ctx: OwnerContext, session_id: str) -> dict | None:
    try:
        return chat_service.get_session(ctx, session_id)
    except Exception as exc:  # noqa: BLE001
        st.error(f"Failed to load the session: {exc}")
        return None


def _load_review(ctx: OwnerContext, session_id: str) -> ReviewFlowState | None:
    try:
        return ReviewService().find_latest_for_session(ctx, session_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Failed to restore review state: %s", exc)
        st.warning(f"Failed to load the review state (chat still works): {exc}")
        return None


def _load_attempt(ctx: OwnerContext, review_id: str) -> ReviewFlowState | None:
    """Load a historical quiz read-only; show a notice on failure without affecting the current page."""
    try:
        return ReviewService().load_attempt(ctx, review_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Failed to load the historical quiz: %s", exc)
        st.warning(f"Failed to load the historical quiz: {exc}")
        return None


def _load_attempts(ctx: OwnerContext, session_id: str) -> list[dict]:
    """Quiz history list; any error degrades to an empty list without affecting the main flow."""
    try:
        return ReviewService().list_attempts(ctx, session_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Failed to load the quiz history list: %s", exc)
        return []


def _load_messages(ctx: OwnerContext, session_id: str) -> list[dict]:
    try:
        return chat_service.list_messages(ctx, session_id, limit=100)
    except Exception as exc:  # noqa: BLE001
        st.error(f"Failed to load messages: {exc}")
        return []


def _render_empty_state() -> None:
    st.markdown("## 🎓 Welcome to the AI Study Assistant")
    st.markdown(
        "Click **'➕ New study session'** on the left to create a session, then upload a courseware file.\n\n"
        "- Supports PDF / DOCX / PPTX / TXT / MD\n"
        "- Outlines, quizzes, and grading results are saved to the cloud, so phone and desktop see the same data\n"
    )


__all__ = ["render_chat_page"]
