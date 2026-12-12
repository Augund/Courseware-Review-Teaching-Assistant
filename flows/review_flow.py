"""CrewAI Flow：复习全流程的状态机。

设计要点（为什么不是一次 kickoff 跑到底）：
  第三阶段有两次必须等待真人的停顿——确认大纲、提交答案。Streamlit 每次
  交互都是一次新的脚本执行，不可能让一个 Python 调用挂在那里等。所以：

  * Flow 每次 kickoff **只推进一个阶段**；
  * 阶段、输入、产物全部由 ReviewService 落到 Supabase；
  * 下一次请求用 review_id 重新构造 Flow，从 current_stage 继续。

状态恢复有两条路，互为备份：
  1. ReviewService.load() 读 review_records.flow_state（权威，业务查询也用它）；
  2. SupabaseFlowPersistence 按 flow_uuid 读 flow_states（CrewAI 侧快照）。
"""

from __future__ import annotations

import logging
from typing import Any

from agents.crewai_runtime import prepare_environment

# 必须在导入 crewai 之前准备好数据目录与控制台编码
prepare_environment()

from crewai.flow.flow import Flow, listen, router, start  # noqa: E402
from crewai.flow.persistence import persist  # noqa: E402
from pydantic import ConfigDict  # noqa: E402

from auth.models import OwnerContext  # noqa: E402
from flows.supabase_persistence import SupabaseFlowPersistence  # noqa: E402
from models.flow_state import ReviewFlowState, ReviewStage  # noqa: E402
from services.review_service import ReviewService  # noqa: E402

logger = logging.getLogger(__name__)

#: 需要等待用户输入的阶段（advance 到这里就停）
WAITING_STAGES = {
    ReviewStage.AWAITING_OUTLINE_CONFIRM,
    ReviewStage.AWAITING_ANSWERS,
    ReviewStage.COMPLETED,
    ReviewStage.FAILED,
}


@persist()
class ReviewFlow(Flow[ReviewFlowState]):
    """一次复习的流程状态机。

    依赖通过字段注入（service / ctx / review_id），不读全局状态，
    因此在测试里可以塞入假 Agent，完全不产生 API 调用。
    """

    model_config = ConfigDict(arbitrary_types_allowed=True, extra="allow")

    service: Any = None
    ctx: Any = None
    review_id: str = ""

    #: 本次 kickoff 携带的输入（由 run_stage 注入）
    pending_file_id: str | None = None
    pending_confirm: bool = False
    pending_settings: Any = None
    pending_answers: dict[str, str] | None = None

    # ------------------------------------------------------------------
    @start()
    def load(self) -> str:
        """从 Supabase 恢复状态，并决定本次要推进哪个阶段。"""
        if self.service is None or self.ctx is None or not self.review_id:
            raise RuntimeError("ReviewFlow 缺少 service / ctx / review_id")

        loaded: ReviewFlowState = self.service.load(self.ctx, self.review_id)
        # 逐字段复制，保留 CrewAI 自己维护的 state.id
        for field_name in ReviewFlowState.model_fields:
            setattr(self.state, field_name, getattr(loaded, field_name))

        # 让 flow state 的 id 与 review_id 对齐，flow_states 表因此可按复习恢复
        try:
            self.state.id = self.review_id  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001 - Flow 内部字段不可写时忽略
            pass

        logger.info("Flow 载入状态：review=%s stage=%s", self.review_id, self.state.current_stage.value)
        return self.state.current_stage.value

    # ------------------------------------------------------------------
    @router(load)
    def route(self) -> str:
        """按当前阶段路由到对应的处理节点。"""
        return self.state.current_stage.value

    # -- Stage 1：读取课件 ---------------------------------------------
    @listen(ReviewStage.IDLE.value)
    def stage_read_file(self) -> str:
        if not self.pending_file_id:
            logger.info("阶段 idle：等待上传课件")
            return self.state.current_stage.value
        self.service.attach_file(self.ctx, self.state, self.pending_file_id)
        return self.state.current_stage.value

    # -- Stage 2：生成大纲 ---------------------------------------------
    @listen(ReviewStage.OUTLINE.value)
    def stage_outline(self) -> str:
        self.service.generate_outline(self.ctx, self.state)
        return self.state.current_stage.value

    @listen(ReviewStage.AWAITING_OUTLINE_CONFIRM.value)
    def stage_wait_outline(self) -> str:
        if not self.pending_confirm:
            logger.info("阶段 awaiting_outline_confirm：等待用户确认大纲")
            return self.state.current_stage.value
        self.service.confirm_outline(self.ctx, self.state, confirmed=True)
        return self.state.current_stage.value

    # -- Stage 3：出题 --------------------------------------------------
    @listen(ReviewStage.EXAM.value)
    def stage_exam(self) -> str:
        self.service.generate_exam(
            self.ctx, self.state, settings=self.pending_settings
        )
        return self.state.current_stage.value

    # -- Stage 4：提交答案 ---------------------------------------------
    @listen(ReviewStage.AWAITING_ANSWERS.value)
    def stage_wait_answers(self) -> str:
        if not self.pending_answers:
            logger.info("阶段 awaiting_answers：等待用户提交答案")
            return self.state.current_stage.value
        self.service.submit_answers(self.ctx, self.state, self.pending_answers)
        return self.state.current_stage.value

    # -- Stage 5：批改 --------------------------------------------------
    @listen(ReviewStage.GRADING.value)
    def stage_grade(self) -> str:
        self.service.grade(self.ctx, self.state)
        return self.state.current_stage.value

    # -- Stage 6：复习建议 ---------------------------------------------
    @listen(ReviewStage.RECOMMENDATION.value)
    def stage_recommend(self) -> str:
        self.service.recommend(self.ctx, self.state)
        return self.state.current_stage.value

    # -- 终态 / 失败 ----------------------------------------------------
    @listen(ReviewStage.COMPLETED.value)
    def stage_done(self) -> str:
        return self.state.current_stage.value

    @listen(ReviewStage.FAILED.value)
    def stage_failed(self) -> str:
        return self.state.current_stage.value


# ----------------------------------------------------------------------
# 便捷入口
# ----------------------------------------------------------------------
def build_flow(
    ctx: OwnerContext,
    review_id: str,
    *,
    service: ReviewService | None = None,
) -> ReviewFlow:
    """构造一个已绑定依赖与持久化后端的 Flow。"""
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
    """推进一个阶段（一次 kickoff），返回落库后的最新状态。"""
    flow = build_flow(ctx, review_id, service=service)
    flow.pending_file_id = file_id
    flow.pending_confirm = confirm_outline
    flow.pending_settings = exam_settings
    flow.pending_answers = answers

    flow.kickoff()
    # 以数据库为准读回，避免依赖 CrewAI 内部状态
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
    """连续推进，直到进入"等待用户"或"已完成"状态。"""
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
