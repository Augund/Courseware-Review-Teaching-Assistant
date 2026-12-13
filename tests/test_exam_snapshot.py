"""第五阶段 · 提交答案后仍可查看原题目。

运行：python -m tests.test_exam_snapshot

对应验收场景：
  1. 开始测验并生成试卷
  2. 提交答案
  3. 批改完成后仍能查看全部原题目
  4. 页面刷新（新 service 实例）后仍能查看原题目
  5. 重新打开历史会话后仍能查看原题目
  6. 用户答案和每题得分正确显示
  7. 标准答案不会在提交前暴露
  8. 新测验不会覆盖旧测验

另有 [A] 段纯离线测试：公开题快照与逐题回顾行的合并逻辑。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from auth import device_auth, owner_manager  # noqa: E402
from auth.models import OwnerContext, PermissionDeniedError  # noqa: E402
from database import chat_repository, review_repository  # noqa: E402
from models.exam_models import ExamPublicData  # noqa: E402
from models.flow_state import ReviewStage  # noqa: E402
from services.review_service import (  # noqa: E402
    ReviewService,
    StageError,
    graded_answers,
    public_exam_snapshot,
    to_public_exam,
    to_public_report,
)
from tests.fakes import SAMPLE_ANSWERS, SAMPLE_TEXT, make_service  # noqa: E402
from tests.harness import Harness, cleanup_owner, require_stage3_schema  # noqa: E402
from ui.components import build_question_review_rows, format_attempt_label  # noqa: E402


def main() -> int:
    h = Harness("第五阶段 · 提交答案后仍可查看原题目")

    _offline_checks(h)

    if not require_stage3_schema():
        h.skip("原题快照数据库测试", "迁移未执行")
        return h.summary()

    owner_ids: list[str] = []
    ctx: OwnerContext | None = None

    try:
        # ==================================================================
        h.section("[准备] 测试 Owner、会话、课件文本")
        created = h.check("创建测试 Owner + 设备", _make_ctx)
        if created is None:
            return h.summary()
        ctx, owner_id = created
        owner_ids.append(owner_id)

        session = h.check(
            "创建复习会话",
            lambda: chat_repository.create_session(owner_id, title="[TEST] 原题快照"),
        )
        if session is None:
            return h.summary()
        session_id = session["id"]

        service = make_service()

        # ==================================================================
        h.section("[场景 1] 生成试卷")
        state = h.check("start() 创建复习", lambda: service.start(ctx, session_id))
        if state is None:
            return h.summary()
        first_review_id = state.review_id

        state = _seed_text(service, ctx, state)
        state = h.check("generate_outline() 生成大纲", lambda: service.generate_outline(ctx, state))
        if state is None:
            return h.summary()
        state = h.check(
            "confirm_outline() 确认大纲",
            lambda: service.confirm_outline(ctx, state, confirmed=True),
        )
        if state is None:
            return h.summary()
        state = h.check("generate_exam() 生成试卷", lambda: service.generate_exam(ctx, state))
        if state is None:
            return h.summary()

        before_row = _row(owner_id, first_review_id)
        before_snapshot = _snapshot_from_row(before_row)
        h.assert_that(
            "数据库里保存了 5 道公开题",
            lambda: _eq(len(before_snapshot["questions"]), 5),
        )
        h.assert_that(
            "公开快照保留选择题全部选项",
            lambda: _eq(
                before_snapshot["questions"][0]["options"],
                ["A. 就绪", "B. 运行", "C. 阻塞", "D. 编译"],
            ),
        )
        h.assert_that(
            "公开快照不含标准答案",
            lambda: _not_in("standard_answer", _dumps(before_snapshot)),
        )
        h.assert_that(
            "公开快照不含评分规则",
            lambda: _not_in("grading_rubric", _dumps(before_snapshot)),
        )
        h.assert_that(
            "内部试卷的评分规则没有进入公开列",
            lambda: _not_in("选 D 得满分", _dumps(before_snapshot)),
        )

        # ==================================================================
        h.section("[安全] 提交前标准答案不暴露")
        public_dict = to_public_exam(state)
        h.assert_that(
            "to_public_exam() 不含任何答案字段",
            lambda: _not_in("standard_answer", _dumps(public_dict)),
        )
        h.assert_that(
            "to_public_exam() 不含 grading_rubric",
            lambda: _not_in("grading_rubric", _dumps(public_dict)),
        )
        rows_before_submit = build_question_review_rows(public_dict, {}, {})
        h.assert_that(
            "提交前的回顾行只有题目，没有标准答案",
            lambda: _all_true("standard_answer" not in row for row in rows_before_submit),
        )
        h.assert_that(
            "提交前的回顾行保留题干与选项",
            lambda: _truthy(
                rows_before_submit[0]["question"] and rows_before_submit[0]["options"]
            ),
        )
        h.expect(
            "同一份试卷不能二次出题（防覆盖）",
            lambda: service.generate_exam(ctx, state),
            StageError,
        )

        # ==================================================================
        h.section("[场景 2] 提交答案")
        state = h.check(
            "submit_answers() 保存答案",
            lambda: service.submit_answers(ctx, state, SAMPLE_ANSWERS),
        )
        if state is None:
            return h.summary()

        submitted_row = _row(owner_id, first_review_id)
        submitted_snapshot = _snapshot_from_row(submitted_row)
        h.assert_that(
            "提交后题目快照逐字未变",
            lambda: _eq(submitted_snapshot, before_snapshot),
        )
        h.assert_that(
            "提交后答案已入库",
            lambda: _eq(submitted_row.get("user_answers"), SAMPLE_ANSWERS),
        )
        h.assert_that(
            "提交后阶段为 grading",
            lambda: _eq(submitted_row.get("current_stage"), "grading"),
        )

        grading_public = to_public_report(state)
        h.assert_that(
            "批改中也能拿到原题（只读）",
            lambda: _eq(len(grading_public["exam"]["questions"]), 5),
        )
        grading_rows = build_question_review_rows(
            grading_public["exam"], state.user_answers, {}
        )
        h.assert_that(
            "批改中 5 题都带用户答案",
            lambda: _all_true(
                row["user_answer"] == SAMPLE_ANSWERS[row["question_id"]]
                for row in grading_rows
            ),
        )
        h.assert_that(
            "批改中不显示标准答案",
            lambda: _all_true("standard_answer" not in row for row in grading_rows),
        )

        # ==================================================================
        h.section("[场景 3] 批改完成后仍能查看全部原题")
        state = h.check("grade() 批改", lambda: service.grade(ctx, state))
        if state is None:
            return h.summary()
        state = h.check("recommend() 生成建议", lambda: service.recommend(ctx, state))
        if state is None:
            return h.summary()

        graded_row = _row(owner_id, first_review_id)
        graded_snapshot = _snapshot_from_row(graded_row)
        h.assert_that(
            "批改完成阶段为 completed",
            lambda: _eq(graded_row.get("current_stage"), "completed"),
        )
        h.assert_that(
            "批改后题目快照逐字未变",
            lambda: _eq(graded_snapshot, before_snapshot),
        )

        report = to_public_report(state)
        review_rows = build_question_review_rows(
            report["exam"], state.user_answers, report["grades"]
        )
        h.assert_that("回顾行数量为 5", lambda: _eq(len(review_rows), 5))
        h.assert_that(
            "每题都能显示得分",
            lambda: _all_true(
                row["awarded_marks"] is not None and row["full_marks"] is not None
                for row in review_rows
            ),
        )
        h.assert_that(
            "各题得分与题号一一对应",
            lambda: _eq(
                {row["question_id"]: row["awarded_marks"] for row in review_rows},
                {"q1": 10.0, "q2": 0.0, "q3": 10.0, "q4": 10.0, "q5": 6.0},
            ),
        )
        h.assert_that(
            "第 2 题用户答案为 A（批改结果一致）",
            lambda: _eq(review_rows[1]["user_answer"], "A"),
        )
        h.assert_that(
            "每道题都带有标准答案（批改后允许展示）",
            lambda: _all_true(row["standard_answer"] for row in review_rows),
        )
        h.assert_that(
            "选题题选项在批改后仍完整",
            lambda: _eq(review_rows[0]["options"], before_snapshot["questions"][0]["options"]),
        )
        h.assert_that(
            "及格线以下仍保留薄弱知识点",
            lambda: _gt(len(report["weak_points"]), 0),
        )
        h.assert_that(
            "薄弱知识点已入库",
            lambda: _gt(len(graded_row.get("weak_knowledge_points") or []), 0),
        )
        h.assert_that(
            "建议已入库",
            lambda: _gt(len(graded_row.get("recommendations") or []), 0),
        )

        # ==================================================================
        h.section("[场景 4] 刷新页面（全新 service 实例）")
        fresh = make_service()
        reloaded = h.check(
            "新实例从数据库恢复已完成测验",
            lambda: fresh.load(ctx, first_review_id),
        )
        if reloaded is None:
            return h.summary()
        h.assert_that(
            "刷新后题目文字逐字一致",
            lambda: _eq(
                [q.question for q in reloaded.exam_questions],
                [q["question"] for q in before_snapshot["questions"]],
            ),
        )
        h.assert_that(
            "刷新后选项逐字一致",
            lambda: _eq(
                reloaded.exam_questions[0].options,
                before_snapshot["questions"][0]["options"],
            ),
        )
        h.assert_that(
            "刷新后用户答案一致",
            lambda: _eq(reloaded.user_answers, SAMPLE_ANSWERS),
        )
        h.assert_that(
            "刷新后百分制一致",
            lambda: _eq(reloaded.grading_results.percent_score, 72.0),
        )
        h.assert_that(
            "刷新后仍能生成逐题得分",
            lambda: _all_true(
                row["awarded_marks"] is not None
                for row in build_question_review_rows(
                    to_public_report(reloaded)["exam"],
                    reloaded.user_answers,
                    to_public_report(reloaded)["grades"],
                )
            ),
        )

        # 列拼装路径（模拟 flow_state 损坏/缺失）也要能恢复原题与薄弱点
        columns_only = h.check(
            "列拼装回退路径恢复",
            lambda: fresh._rebuild_from_row(ctx, _row(owner_id, first_review_id)),
        )
        if columns_only is not None:
            h.assert_that(
                "回退路径题目数正确",
                lambda: _eq(len(columns_only.exam_questions), 5),
            )
            h.assert_that(
                "回退路径保留薄弱知识点",
                lambda: _gt(len(columns_only.grading_results.weak_points), 0),
            )
            h.assert_that(
                "回退路径保留建议",
                lambda: _gt(len(columns_only.recommendations), 0),
            )

        # ==================================================================
        h.section("[场景 5] 重新打开历史会话")
        attempts = h.check(
            "list_attempts() 汇总历史测验",
            lambda: fresh.list_attempts(ctx, session_id),
        )
        if attempts is not None:
            h.assert_that("历史测验 1 条", lambda: _eq(len(attempts), 1))
            h.assert_that(
                "历史测验摘要含题数与得分",
                lambda: _eq(
                    (attempts[0]["question_count"], attempts[0]["percent_score"]),
                    (5, 72.0),
                ),
            )
            h.assert_that(
                "历史测验摘要不泄露题目内容",
                lambda: _not_in("standard_answer", _dumps(attempts)),
            )
            h.assert_that(
                "下拉文案可生成",
                lambda: _in("测验 #1", format_attempt_label(attempts[0])),
            )

        reopened = h.check(
            "find_latest_for_session() 重新打开会话",
            lambda: make_service().find_latest_for_session(ctx, session_id),
        )
        if reopened is not None:
            h.assert_that(
                "重新打开后定位到同一次测验",
                lambda: _eq(reopened.review_id, first_review_id),
            )
            h.assert_that(
                "重新打开后原题仍在",
                lambda: _eq(len(reopened.exam_questions), 5),
            )

        # ==================================================================
        h.section("[场景 8] 新测验不覆盖旧测验")
        old_row = _row(owner_id, first_review_id)
        retaken = h.check(
            "retake() 重新出题",
            lambda: fresh.retake(ctx, reloaded),
        )
        if retaken is None:
            return h.summary()

        h.assert_that(
            "retake 返回新的 review_id",
            lambda: _neq(retaken.review_id, first_review_id),
        )
        h.assert_that(
            "retake 后 attempt_no 递增为 2",
            lambda: _eq(retaken.attempt_no, 2),
        )
        h.assert_that(
            "新测验处于等待作答",
            lambda: _eq(retaken.current_stage, ReviewStage.AWAITING_ANSWERS),
        )

        after_row = _row(owner_id, first_review_id)
        h.assert_that(
            "旧记录的题目快照一个字节都没变",
            lambda: _eq(_snapshot_from_row(after_row), _snapshot_from_row(old_row)),
        )
        h.assert_that(
            "旧记录的答案仍在",
            lambda: _eq(after_row.get("user_answers"), SAMPLE_ANSWERS),
        )
        h.assert_that(
            "旧记录的批改结果仍在",
            lambda: _eq(len(after_row.get("grading_results") or []), 5),
        )
        h.assert_that(
            "旧记录的阶段仍是 completed",
            lambda: _eq(after_row.get("current_stage"), "completed"),
        )
        h.assert_that(
            "旧记录的 updated_at 未被改写",
            lambda: _eq(after_row.get("updated_at"), old_row.get("updated_at")),
        )

        both = h.check("历史测验变为 2 条", lambda: fresh.list_attempts(ctx, session_id))
        if both is not None:
            h.assert_that(
                "历史测验包含新旧两次",
                lambda: _eq(
                    {item["review_id"] for item in both},
                    {first_review_id, retaken.review_id},
                ),
            )
            h.assert_that(
                "最新一次排在第一位",
                lambda: _eq(both[0]["review_id"], retaken.review_id),
            )

        h.assert_that(
            "find_latest_for_session() 指向新测验",
            lambda: _eq(
                fresh.find_latest_for_session(ctx, session_id).review_id,
                retaken.review_id,
            ),
        )
        h.assert_that(
            "旧测验仍可按 id 只读打开",
            lambda: _eq(
                fresh.load_attempt(ctx, first_review_id).grading_results.percent_score,
                72.0,
            ),
        )

        # 旧测验的题目在新测验生成后依然可渲染
        old_public = to_public_report(fresh.load_attempt(ctx, first_review_id))
        old_rows = build_question_review_rows(
            old_public["exam"], SAMPLE_ANSWERS, old_public["grades"]
        )
        h.assert_that(
            "旧测验的题干在新测验生成后仍完整",
            lambda: _eq(
                [row["question"] for row in old_rows],
                [q["question"] for q in before_snapshot["questions"]],
            ),
        )

        # 错题重练同样新建记录
        second_row = _row(owner_id, retaken.review_id)
        second_snapshot = _snapshot_from_row(second_row)
        retaken_state = fresh.load_attempt(ctx, retaken.review_id)
        retaken_state = fresh.submit_answers(
            ctx,
            retaken_state,
            {"q1": "A", "q2": "A", "q3": "错", "q4": "乱写", "q5": "只答一点"},
        )
        retaken_state = fresh.grade(ctx, retaken_state)
        weak_state = h.check(
            "retake_weak() 只练错题",
            lambda: fresh.retake_weak(ctx, retaken_state),
        )
        if weak_state is not None:
            h.assert_that(
                "错题重练也是新 review",
                lambda: _neq(weak_state.review_id, retaken.review_id),
            )
            h.assert_that(
                "第二次重练 attempt_no 为 3",
                lambda: _eq(weak_state.attempt_no, 3),
            )
            h.assert_that(
                "第 2 次测验的题目未被覆盖",
                lambda: _eq(
                    _snapshot_from_row(_row(owner_id, retaken.review_id)),
                    second_snapshot,
                ),
            )

        # ==================================================================
        h.section("[安全] 历史快照只读导出仍不泄露内部试卷")
        snapshot_export = public_exam_snapshot(_row(owner_id, first_review_id))
        h.assert_that(
            "public_exam_snapshot() 不含 standard_answer",
            lambda: _not_in("standard_answer", _dumps(snapshot_export)),
        )
        h.assert_that(
            "graded_answers() 只含批改展示字段",
            lambda: _eq(
                sorted(graded_answers(_row(owner_id, first_review_id))["q1"].keys()),
                sorted(
                    [
                        "awarded_marks",
                        "explanation",
                        "full_marks",
                        "grading_status",
                        "knowledge_point",
                        "score_basis",
                        "standard_answer",
                        "user_answer",
                    ]
                ),
            ),
        )
        reloaded_public = ExamPublicData.model_validate(snapshot_export)
        h.assert_that(
            "快照能被 ExamPublicData 无损还原",
            lambda: _eq(len(reloaded_public.questions), 5),
        )

        # ==================================================================
        h.section("[隔离] 其他 Owner 无法读取")
        other = h.check("创建 Owner B + 设备", _make_ctx)
        if other is not None:
            other_ctx, other_owner = other
            owner_ids.append(other_owner)
            h.expect(
                "Owner B 无法加载 Owner A 的历史测验",
                lambda: fresh.load_attempt(other_ctx, first_review_id),
                PermissionDeniedError,
            )
            h.expect(
                "Owner B 无法列出 Owner A 会话的测验",
                lambda: fresh.list_attempts(other_ctx, session_id),
                PermissionDeniedError,
            )

    finally:
        h.section("[清理]")
        h.check("清理测试数据", lambda: _cleanup(owner_ids))

    return h.summary()


# ---------------------------------------------------------------------------
# [A] 纯离线测试
# ---------------------------------------------------------------------------
def _offline_checks(h: Harness) -> None:
    h.section("[A1] 回顾行合并（纯函数，无数据库）")
    exam = {
        "exam_id": "e1",
        "title": "测验",
        "total_marks": 30,
        "questions": [
            {
                "question_id": "q1",
                "question_type": "multiple_choice",
                "question": "哪个不是进程状态？",
                "options": ["A. 就绪", "B. 运行", "C. 阻塞", "D. 编译"],
                "marks": 10,
                "chapter": "第 2 章",
                "knowledge_point": "进程状态",
                "difficulty": "easy",
            },
            {
                "question_id": "q2",
                "question_type": "fill_in_blank",
                "question": "调度算法叫 ______。",
                "options": None,
                "marks": 10,
                "chapter": None,
                "knowledge_point": "时间片轮转",
                "difficulty": "medium",
            },
            {
                "question_id": "q3",
                "question_type": "short_answer",
                "question": "简述进程与线程的区别。",
                "options": None,
                "marks": 10,
                "chapter": None,
                "knowledge_point": "进程与线程的区别",
                "difficulty": "hard",
            },
        ],
    }
    answers = {"q1": "A", "q2": "", "q3": "进程是资源单位"}
    grades = {
        "q1": {
            "user_answer": "A",
            "standard_answer": "D",
            "full_marks": 10.0,
            "awarded_marks": 0.0,
            "grading_status": "incorrect",
            "explanation": "答案错误。",
            "knowledge_point": "进程状态",
            "score_basis": "客观题按标准答案精确匹配",
        }
    }

    rows = build_question_review_rows(exam, answers, grades)
    h.assert_that("每题一行", lambda: _eq(len(rows), 3))
    h.assert_that("题号顺序正确", lambda: _eq([r["index"] for r in rows], [1, 2, 3]))
    h.assert_that(
        "题干原样保留",
        lambda: _eq(rows[0]["question"], "哪个不是进程状态？"),
    )
    h.assert_that("选择题选项完整", lambda: _eq(len(rows[0]["options"] or []), 4))
    h.assert_that("填空题无选项", lambda: _eq(rows[1]["options"], None))
    h.assert_that("已批改题有得分", lambda: _eq(rows[0]["awarded_marks"], 0.0))
    h.assert_that("未批改题标记待批改", lambda: _eq(rows[1]["status_label"], "🕓 待批改"))
    h.assert_that("未批改题没有标准答案", lambda: _all_true("standard_answer" not in rows[i] for i in (1, 2)))
    h.assert_that(
        "未作答的填空显示空答案",
        lambda: _eq(rows[1]["user_answer"], ""),
    )
    h.assert_that(
        "简答题保留用户答案",
        lambda: _eq(rows[2]["user_answer"], "进程是资源单位"),
    )
    h.assert_that(
        "批改状态文案正确",
        lambda: _eq(rows[0]["status_label"], "❌ 错误"),
    )

    # 公开试卷里若出现答案字段，合并逻辑不应把它带出去（纵深防御）
    h.assert_that(
        "内部答案字段不会通过快照进入回顾行",
        lambda: _not_in("grading_rubric", _dumps(rows)),
    )

    h.assert_that(
        "空试卷返回空列表",
        lambda: _eq(build_question_review_rows(None, None, None), []),
    )


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------
def _make_ctx() -> tuple[OwnerContext, str]:
    owner, key = owner_manager.create_owner()
    bind = device_auth.bind_device(key, "Snapshot Test Device")
    return device_auth.verify_device(bind.device_token), owner["owner_id"]


def _seed_text(service: ReviewService, ctx: OwnerContext, state):
    """跳过 Storage，直接把课件文本塞进状态。"""
    state.extracted_text = SAMPLE_TEXT
    state.source_filename = "demo.md"
    state.current_stage = ReviewStage.OUTLINE
    return service.save(ctx, state)


def _row(owner_id: str, review_id: str) -> dict:
    row = review_repository.get_review_record(owner_id, review_id=review_id)
    assert row is not None, f"复习记录不存在：{review_id}"
    return row


def _snapshot_from_row(row: dict) -> dict:
    return public_exam_snapshot(row)


def _cleanup(owner_ids: list[str]) -> None:
    for owner_id in owner_ids:
        cleanup_owner(owner_id)
        assert owner_manager.get_owner(owner_id) is None, f"owner {owner_id} 未被清理"


def _dumps(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _eq(actual, expected) -> None:
    assert actual == expected, f"期望 {expected!r}，实际 {actual!r}"


def _neq(a, b) -> None:
    assert a != b, f"两者不应相等：{a!r}"


def _gt(actual, expected) -> None:
    assert actual > expected, f"期望 > {expected}，实际 {actual}"


def _truthy(value) -> None:
    assert value, f"期望非空，实际 {value!r}"


def _in(needle: str, haystack: str) -> None:
    assert needle in haystack, f"{needle!r} 不在其中"


def _not_in(needle: str, haystack: str) -> None:
    assert needle not in haystack, f"不该出现 {needle!r}"


def _all_true(values) -> None:
    items = list(values)
    assert all(items), f"存在 False：{items}"


if __name__ == "__main__":
    sys.exit(main())
