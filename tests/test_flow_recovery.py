"""第三阶段 · 流程恢复与会话隔离测试。

运行：python -m tests.test_flow_recovery

覆盖：
  测试 13 能从数据库恢复未完成的测验
  测试 14 不同 session 的数据互相隔离
  附加    CrewAI Flow 推进阶段 + flow_states 落库 + 跨 Owner 拒绝
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# 必须在导入 crewai 之前指定可写的数据目录（容器 / 受限环境必需）
os.environ.setdefault("CREWAI_DATA_DIR", str(Path.cwd() / ".crewai-data"))

from auth import device_auth, owner_manager  # noqa: E402
from auth.models import OwnerContext, PermissionDeniedError  # noqa: E402
from database import chat_repository, review_repository  # noqa: E402
from database.supabase_client import get_supabase_client  # noqa: E402
from models.flow_state import ReviewStage  # noqa: E402
from services.review_service import ReviewService  # noqa: E402
from tests.fakes import SAMPLE_ANSWERS, SAMPLE_TEXT, make_service  # noqa: E402
from tests.harness import Harness, cleanup_owner, require_stage3_schema  # noqa: E402


def main() -> int:
    h = Harness("第三阶段 · 流程恢复与会话隔离")
    if not require_stage3_schema():
        return 2

    owner_ids: list[str] = []
    ctx: OwnerContext | None = None
    other_ctx: OwnerContext | None = None

    try:
        # ------------------------------------------------------------------
        h.section("[准备] 两个 Owner、两个会话")
        ctx, owner_a, token_a = h.check("创建 Owner A + 设备", _make_ctx)
        if ctx is None:
            return h.summary()
        owner_ids.append(owner_a)

        other_ctx, owner_b, _ = h.check("创建 Owner B + 设备", _make_ctx)
        if other_ctx is None:
            return h.summary()
        owner_ids.append(owner_b)

        session_1 = chat_repository.create_session(owner_a, title="[TEST] 会话 1")
        session_2 = chat_repository.create_session(owner_a, title="[TEST] 会话 2")

        service = make_service()

        # ------------------------------------------------------------------
        h.section("[测试 13] 生成试卷后中断，再从数据库恢复")
        state_1 = service.start(ctx, session_1["id"])
        state_1 = _seed_text(service, ctx, state_1)          # 跳过 Storage，直接给文本
        state_1 = service.generate_outline(ctx, state_1)
        state_1 = service.confirm_outline(ctx, state_1, confirmed=True)
        state_1 = service.generate_exam(ctx, state_1)

        h.assert_that(
            "出题后停在等待作答", lambda: _eq(state_1.current_stage, ReviewStage.AWAITING_ANSWERS)
        )
        question_ids = [q.question_id for q in state_1.exam_questions]
        h.assert_that("恢复前有 5 道题", lambda: _eq(len(question_ids), 5))
        print(f"       review_id={state_1.review_id} 题目={question_ids}")

        # —— 模拟 Cloud 重启：全新的 service 实例，无任何内存状态 ——
        fresh_service = make_service()
        resumed = h.check(
            "新实例 resume() 从数据库恢复",
            lambda: fresh_service.resume(ctx, state_1.review_id),
        )
        if resumed is None:
            return h.summary()

        h.assert_that(
            "恢复后阶段正确",
            lambda: _eq(resumed["current_stage"], ReviewStage.AWAITING_ANSWERS.value),
        )
        h.assert_that("恢复后仍是 5 题", lambda: _eq(resumed["question_count"], 5))
        h.assert_that("恢复后未作答", lambda: _eq(resumed["answered_count"], 0))
        h.assert_that(
            "恢复后题目 id 完全一致",
            lambda: _eq([q.question_id for q in resumed["state"].exam_questions], question_ids),
        )
        h.assert_that(
            "恢复后标准答案仍在（内部卷未丢）",
            lambda: _eq(
                resumed["state"].internal_exam_data.by_id(question_ids[0]).standard_answer,
                state_1.internal_exam_data.by_id(question_ids[0]).standard_answer,
            ),
        )
        h.assert_that(
            "恢复后大纲仍在",
            lambda: _gt(len(resumed["state"].course_outline.all_topics()), 0),
        )

        # ------------------------------------------------------------------
        h.section("[测试 13-续] 换设备（刷新）后继续答题")
        refreshed_ctx = h.check(
            "用同一设备 Token 重新解析身份（模拟浏览刷新）",
            lambda: device_auth.verify_device(token_a),
        )
        resumed_state = resumed["state"]
        resumed_state = h.check(
            "提交答案",
            lambda: fresh_service.submit_answers(refreshed_ctx, resumed_state, SAMPLE_ANSWERS),
        )
        if resumed_state is None:
            return h.summary()

        resumed_state = h.check(
            "批改",
            lambda: fresh_service.grade(refreshed_ctx, resumed_state),
        )
        if resumed_state is None:
            return h.summary()
        h.assert_that(
            "百分制仍为 72", lambda: _eq(resumed_state.grading_results.percent_score, 72.0)
        )

        # 再次全新实例，确认批改结果也持久化了
        again = make_service().load(ctx, state_1.review_id)
        h.assert_that(
            "重新加载后批改结果仍在",
            lambda: _eq(again.grading_results.percent_score, 72.0),
        )
        h.assert_that(
            "重新加载后答案仍在", lambda: _eq(len(again.user_answers), 5)
        )

        # ------------------------------------------------------------------
        h.section("[测试 14] 不同 session 隔离")
        state_2 = make_service().start(ctx, session_2["id"])
        state_2 = _seed_text(service, ctx, state_2)
        state_2 = service.generate_outline(ctx, state_2)
        state_2 = service.confirm_outline(ctx, state_2, confirmed=True)
        state_2 = service.generate_exam(ctx, state_2)

        h.assert_that(
            "两个 session 的 review_id 不同",
            lambda: _neq(state_1.review_id, state_2.review_id),
        )
        h.assert_that(
            "会话 2 的答案仍为空（没被会话 1 污染）",
            lambda: _eq(len(state_2.user_answers), 0),
        )
        h.assert_that(
            "会话 1 的答案仍为 5 条",
            lambda: _eq(len(make_service().load(ctx, state_1.review_id).user_answers), 5),
        )
        h.assert_that(
            "会话 1 的题目快照未变",
            lambda: _eq(
                [q.question for q in make_service().load(ctx, state_1.review_id).exam_questions],
                [q.question for q in state_1.exam_questions],
            ),
        )

        # ------------------------------------------------------------------
        h.section("[附加] 重练新建记录，旧试卷保留")
        old_review = state_1.review_id
        old_questions = [
            q.question for q in make_service().load(ctx, old_review).exam_questions
        ]
        retaken = h.check(
            "retake() 新建测验记录",
            lambda: service.retake(ctx, state_1),
        )
        if retaken is not None:
            h.assert_that(
                "重练后 review_id 变化", lambda: _neq(retaken.review_id, old_review)
            )
            h.assert_that(
                "旧记录题目未被覆盖",
                lambda: _eq(
                    [q.question for q in make_service().load(ctx, old_review).exam_questions],
                    old_questions,
                ),
            )
            h.assert_that(
                "旧记录批改结果未被覆盖",
                lambda: _eq(
                    make_service().load(ctx, old_review).grading_results.percent_score,
                    72.0,
                ),
            )
            h.assert_that(
                "find_latest_for_session 指向新记录",
                lambda: _eq(
                    service.find_latest_for_session(ctx, session_1["id"]).review_id,
                    retaken.review_id,
                ),
            )

        # find_latest_for_session 也要各取各的
        latest_1 = service.find_latest_for_session(ctx, session_1["id"])
        latest_2 = service.find_latest_for_session(ctx, session_2["id"])
        h.assert_that(
            "按 session 找回的是各自的复习",
            lambda: _eq(
                (latest_1.review_id, latest_2.review_id),
                (retaken.review_id if retaken else None, state_2.review_id),
            ),
        )

        record_2 = review_repository.get_review_record(owner_a, review_id=state_2.review_id) or {}
        h.assert_that(
            "会话 2 的数据库记录阶段独立",
            lambda: _eq(record_2.get("current_stage"), "awaiting_answers"),
        )

        # ------------------------------------------------------------------
        h.section("[附加] 跨 Owner 拒绝")
        h.expect(
            "Owner B 无法加载 Owner A 的复习",
            lambda: make_service().load(other_ctx, state_1.review_id),
            PermissionDeniedError,
        )

        # ------------------------------------------------------------------
        h.section("[附加] CrewAI Flow 推进与 flow_states 落库")
        try:
            from flows.review_flow import advance

            advanced = h.check(
                "Flow 从 awaiting_answers 推进到 grading",
                lambda: advance(
                    ctx,
                    state_2.review_id,
                    service=service,
                    answers=SAMPLE_ANSWERS,
                ),
            )
            if advanced is not None:
                h.assert_that(
                    "Flow 推进后阶段为 grading 或更后",
                    lambda: _in(
                        advanced.current_stage,
                        {ReviewStage.GRADING, ReviewStage.RECOMMENDATION, ReviewStage.COMPLETED},
                    ),
                )

            rows = (
                get_supabase_client()
                .table("flow_states")
                .select("flow_uuid, method_name")
                .eq("owner_id", owner_a)
                .execute()
                .data
            )
            h.assert_that("flow_states 有记录", lambda: _gt(len(rows), 0))
            print(f"       flow_states 行数={len(rows)}")

        except ImportError as exc:  # pragma: no cover
            h.skip("CrewAI Flow 测试", f"未安装 crewai：{exc}")

    finally:
        h.section("[清理]")
        h.check("清理测试数据", lambda: _cleanup(owner_ids))

    return h.summary()


# ---------------------------------------------------------------------------
def _make_ctx() -> tuple[OwnerContext, str, str]:
    """创建 Owner + 设备，返回 (上下文, owner_id, 设备 Token)。"""
    owner, key = owner_manager.create_owner()
    bind = device_auth.bind_device(key, "Recovery Test Device")
    ctx = device_auth.verify_device(bind.device_token)
    return ctx, owner["owner_id"], bind.device_token


def _seed_text(service: ReviewService, ctx: OwnerContext, state):
    """跳过 Storage，直接把课件文本塞进状态（用于快速构造场景）。"""
    state.extracted_text = SAMPLE_TEXT
    state.source_filename = "demo.md"
    state.current_stage = ReviewStage.OUTLINE
    return service.save(ctx, state)


def _cleanup(owner_ids: list[str]) -> None:
    for owner_id in owner_ids:
        cleanup_owner(owner_id)
        assert owner_manager.get_owner(owner_id) is None, f"owner {owner_id} 未被清理"


def _eq(actual, expected) -> None:
    assert actual == expected, f"期望 {expected!r}，实际 {actual!r}"


def _neq(a, b) -> None:
    assert a != b, f"两者不应相等：{a!r}"


def _gt(actual, expected) -> None:
    assert actual > expected, f"期望 > {expected}，实际 {actual}"


def _in(value, allowed) -> None:
    assert value in allowed, f"{value} 不在 {allowed}"


if __name__ == "__main__":
    sys.exit(main())
