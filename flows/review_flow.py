"""CrewAI Flow: state machine for the full review flow.

Design notes (why not a single kickoff to the end):
  Phase 3 has two pauses that must wait for a human — confirming the outline and submitting answers.
  Each Streamlit interaction is a new script run, so a Python call cannot just sit and wait. Therefore:

  * Each Flow kickoff **advances exactly one stage**;
  * Stages, inputs, and artifacts are all persisted to Supabase by ReviewService;
  * The next request rebuilds the Flow with the review_id and continues from current_stage.

State recovery has two paths that back each other up:
  1. ReviewService.load() reads review_records.flow_state (authoritative; business queries use it too);
  2. SupabaseFlowPersistence reads flow_states by flow_uuid (CrewAI-side snapshot).
"""

from __future__ import annotations

import logging
from typing import Any

from agents.crewai_runtime import prepare_environment

# The data directory and console encoding must be prepared before importing crewai
prepare_environment()

from crewai.flow.flow import Flow, listen, router, start  # noqa: E402
from crewai.flow.persistence import persist  # noqa: E402
from pydantic import ConfigDict  # noqa: E402

from auth.models import OwnerContext  # noqa: E402
from flows.supabase_persistence import SupabaseFlowPersistence  # noqa: E402
from models.flow_state import ReviewFlowState, ReviewStage  # noqa: E402
from services.review_service import ReviewService  # noqa: E402

logger = logging.getLogger(__name__)

#: Stages that wait for user input (advance stops here)
WAITING_STAGES = {
    ReviewStage.AWAITING_OUTLINE_CONFIRM,
    ReviewStage.AWAITING_ANSWERS,
    ReviewStage.COMPLETED,
    ReviewStage.FAILED,
}


@persist()
class ReviewFlow(Flow[ReviewFlowState]):
    """The state machine for one review flow.

    Dependencies are injected as fields (service / ctx / review_id) and no global state is read,
    so tests can inject fake Agents with no API calls at all.
    """

    model_config = ConfigDict(arbitrary_types_allowed=True, extra="allow")

    service: Any = None
    ctx: Any = None
    review_id: str = ""

    #: Inputs carried by this kickoff (injected by run_stage)
    pending_file_id: str | None = None
    pending_confirm: bool = False
    pending_settings: Any = None
    pending_answers: dict[str, str] | None = None

    # ------------------------------------------------------------------
    @start()
    def load(self) -> str:
        """Restore state from Supabase and decide which stage to advance this time."""
        if self.service is None or self.ctx is None or not self.review_id:
            raise RuntimeError("ReviewFlow is missing service / ctx / review_id")

        loaded: ReviewFlowState = self.service.load(self.ctx, self.review_id)
        # Copy field by field, preserving the state.id maintained by CrewAI itself
        for field_name in ReviewFlowState.model_fields:
            setattr(self.state, field_name, getattr(loaded, field_name))

        # Align the flow state's id with review_id so flow_states can be recovered per review
        try:
            self.state.id = self.review_id  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001 - ignore when Flow's internal field is not writable
            pass

        logger.info("Flow state loaded: review=%s stage=%s", self.review_id, self.state.current_stage.value)
        return self.state.current_stage.value

    # ------------------------------------------------------------------
    @router(load)
    def route(self) -> str:
        """Route to the handler node for the current stage."""
        return self.state.current_stage.value

    # -- Stage 1: read courseware ---------------------------------------
    @listen(ReviewStage.IDLE.value)
    def stage_read_file(self) -> str:
        if not self.pending_file_id:
            logger.info("Stage idle: waiting for courseware upload")
            return self.state.current_stage.value
        self.service.attach_file(self.ctx, self.state, self.pending_file_id)
        return self.state.current_stage.value

    # -- Stage 2: generate outline --------------------------------------
    @listen(ReviewStage.OUTLINE.value)
    def stage_outline(self) -> str:
        self.service.generate_outline(self.ctx, self.state)
        return self.state.current_stage.value

    @listen(ReviewStage.AWAITING_OUTLINE_CONFIRM.value)
    def stage_wait_outline(self) -> str:
        if not self.pending_confirm:
            logger.info("Stage awaiting_outline_confirm: waiting for the user to confirm the outline")
            return self.state.current_stage.value
        self.service.confirm_outline(self.ctx, self.state, confirmed=True)
        return self.state.current_stage.value

    # -- Stage 3: generate exam -----------------------------------------
    @listen(ReviewStage.EXAM.value)
    def stage_exam(self) -> str:
        self.service.generate_exam(
            self.ctx, self.state, settings=self.pending_settings
        )
        return self.state.current_stage.value

    # -- Stage 4: submit answers ----------------------------------------
    @listen(ReviewStage.AWAITING_ANSWERS.value)
    def stage_wait_answers(self) -> str:
        if not self.pending_answers:
            logger.info("Stage awaiting_answers: waiting for the user to submit answers")
            return self.state.current_stage.value
        self.service.submit_answers(self.ctx, self.state, self.pending_answers)
        return self.state.current_stage.value

    # -- Stage 5: grading -----------------------------------------------
    @listen(ReviewStage.GRADING.value)
    def stage_grade(self) -> str:
        self.service.grade(self.ctx, self.state)
        return self.state.current_stage.value

    # -- Stage 6: study recommendations ---------------------------------
    @listen(ReviewStage.RECOMMENDATION.value)
    def stage_recommend(self) -> str:
        self.service.recommend(self.ctx, self.state)
        return self.state.current_stage.value

    # -- terminal / failure ---------------------------------------------
    @listen(ReviewStage.COMPLETED.value)
    def stage_done(self) -> str:
        return self.state.current_stage.value

    @listen(ReviewStage.FAILED.value)
    def stage_failed(self) -> str:
        return self.state.current_stage.value


# ----------------------------------------------------------------------
# Convenience entry points
# ----------------------------------------------------------------------
def build_flow(
    ctx: OwnerContext,
    review_id: str,
    *,
    service: ReviewService | None = None,
) -> ReviewFlow:
    """Construct a Flow with its dependencies and persistence backend bound."""
    flow = ReviewFlow()
    flow.service = service or ReviewService()
    flow.ctx = ctx
    flow.review_id = review_id
    flow.install_persistence(
        SupabaseFlowPersistence(owner_id=ctx.owner_id, review_id=review_id)
    )
    return flow


def run_stage(
    ctx: OwnerContext,
    review_id: str,
    *,
    service: ReviewService | None = None,
    file_id: str | None = None,
    confirm_outline: bool = False,
    exam_settings: Any | None = None,
    answers: dict[str, str] | None = None,
) -> ReviewFlowState:
    """Advance one stage (one kickoff) and return the latest persisted state."""
    flow = build_flow(ctx, review_id, service=service)
    flow.pending_file_id = file_id
    flow.pending_confirm = confirm_outline
    flow.pending_settings = exam_settings
    flow.pending_answers = answers

    flow.kickoff()
    # Read back from the database rather than relying on CrewAI's internal state
    return (service or flow.service).load(ctx, review_id)


def advance(
    ctx: OwnerContext,
    review_id: str,
    *,
    service: ReviewService | None = None,
    file_id: str | None = None,
    confirm_outline: bool = False,
    exam_settings: Any | None = None,
    answers: dict[str, str] | None = None,
    max_steps: int = 8,
) -> ReviewFlowState:
    """Keep advancing until reaching a "waiting for user" or "completed" state."""
    svc = service or ReviewService()
    state = run_stage(
        ctx,
        review_id,
        service=svc,
        file_id=file_id,
        confirm_outline=confirm_outline,
        exam_settings=exam_settings,
        answers=answers,
    )

    for _ in range(max_steps):
        if state.current_stage in WAITING_STAGES:
            break
        state = run_stage(ctx, review_id, service=svc)
    return state


__all__ = ["ReviewFlow", "WAITING_STAGES", "advance", "build_flow", "run_stage"]
