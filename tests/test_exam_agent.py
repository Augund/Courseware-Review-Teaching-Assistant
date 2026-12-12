"""第三阶段 · 出题考官测试（离线）。

运行：python -m tests.test_exam_agent

重点验证：公开卷绝不含答案；内部卷与公开卷严格一致。
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agents.crewai_runtime import AgentOutputError  # noqa: E402
from agents.examiner import Examiner  # noqa: E402
from agents.outline_teacher import OutlineTeacher  # noqa: E402
from models.exam_models import ExamSettings, QuestionType  # noqa: E402
from tests.fakes import EXAM_PAYLOAD, SAMPLE_TEXT, exam_runner, outline_runner  # noqa: E402
from tests.harness import Harness  # noqa: E402


def main() -> int:
    h = Harness("第三阶段 · 出题考官")

    outline = h.check(
        "准备大纲",
        lambda: OutlineTeacher(runner=outline_runner).generate(SAMPLE_TEXT),
    )
    if outline is None:
        return h.summary()

    examiner = Examiner(runner=exam_runner)

    # ------------------------------------------------------------------
    h.section("[1/6] 默认出 5 道题")
    result = h.check("generate() 返回 ExamResult", lambda: examiner.generate(outline))
    if result is None:
        return h.summary()

    h.assert_that("默认题数为 5", lambda: _eq(len(result.public.questions), 5))
    h.assert_that(
        "题型覆盖四种",
        lambda: _eq(
            sorted({q.question_type.value for q in result.public.questions}),
            sorted(
                [
                    QuestionType.MULTIPLE_CHOICE.value,
                    QuestionType.TRUE_FALSE.value,
                    QuestionType.FILL_IN_BLANK.value,
                    QuestionType.SHORT_ANSWER.value,
                ]
            ),
        ),
    )
    h.assert_that("总分 = 各题之和（50）", lambda: _eq(result.public.total_marks, 50.0))
    h.assert_that(
        "章节与知识点都已填写",
        lambda: _all_true([bool(q.knowledge_point) for q in result.public.questions]),
    )

    # ------------------------------------------------------------------
    h.section("[2/6] 公开卷不含答案（核心安全要求）")
    public_json = json.dumps(result.public_payload(), ensure_ascii=False)
    for leaked in ("standard_answer", "grading_rubric", "scoring_points", "accepted_answers"):
        h.assert_that(
            f"公开数据中不存在 {leaked}",
            lambda leaked=leaked: _not_in(leaked, public_json),
        )
    h.assert_that(
        "公开数据里没有答案文本（抽样检查）",
        lambda: _not_in("同一进程内的线程共享地址空间", public_json),
    )

    # 每个可见题目字段都是白名单内字段
    allowed = {
        "question_id", "question_type", "question", "options",
        "marks", "chapter", "knowledge_point", "difficulty",
    }
    h.assert_that(
        "每个题目只含白名单字段",
        lambda: _all_true(
            set(q) <= allowed for q in result.public_payload()["questions"]
        ),
    )

    # ------------------------------------------------------------------
    h.section("[3/6] 内部卷完整")
    h.assert_that("内部题数 = 公开题数", lambda: _eq(len(result.internal.questions), 5))
    h.assert_that(
        "每题都有标准答案",
        lambda: _all_true(bool(q.standard_answer.strip()) for q in result.internal.questions),
    )
    h.assert_that(
        "每题都有评分规则",
        lambda: _all_true(bool(q.grading_rubric.strip()) for q in result.internal.questions),
    )
    h.assert_that(
        "简答题有得分点",
        lambda: _gt(len(result.internal.by_id("q5").scoring_points), 0),
    )
    h.assert_that(
        "公开卷与内部卷题目 id 一致",
        lambda: _assert_consistent(result),
    )

    # ------------------------------------------------------------------
    h.section("[4/6] 用户可配置")
    small = h.check(
        "指定 3 道题时按数量校验",
        lambda: examiner.generate(
            outline,
            ExamSettings(question_count=3),
            strict_count=False,
        ),
    )
    if small is not None:
        h.assert_that(
            "strict_count=False 时保留全部题目",
            lambda: _eq(len(small.public.questions), 5),
        )

    h.expect(
        "数量不符且 strict_count=True 时报错",
        lambda: examiner.generate(outline, ExamSettings(question_count=3)),
        AgentOutputError,
    )

    # ------------------------------------------------------------------
    h.section("[5/6] 非法输出被拒绝")
    missing_rubric = json.loads(json.dumps(EXAM_PAYLOAD))
    del missing_rubric["questions"][0]["grading_rubric"]
    h.expect(
        "缺少评分规则时拒绝出题",
        lambda: Examiner(runner=lambda d, e: json.dumps(missing_rubric, ensure_ascii=False)).generate(outline),
        AgentOutputError,
    )

    missing_answer = json.loads(json.dumps(EXAM_PAYLOAD))
    del missing_answer["questions"][1]["standard_answer"]
    h.expect(
        "缺少标准答案时拒绝出题",
        lambda: Examiner(runner=lambda d, e: json.dumps(missing_answer, ensure_ascii=False)).generate(outline),
        AgentOutputError,
    )

    no_options = json.loads(json.dumps(EXAM_PAYLOAD))
    no_options["questions"][0]["options"] = []
    h.expect(
        "选择题没有选项时拒绝出题",
        lambda: Examiner(runner=lambda d, e: json.dumps(no_options, ensure_ascii=False)).generate(outline),
        AgentOutputError,
    )

    bad_marks = json.loads(json.dumps(EXAM_PAYLOAD))
    bad_marks["questions"][0]["marks"] = 0
    h.expect(
        "分值为 0 时拒绝出题",
        lambda: Examiner(runner=lambda d, e: json.dumps(bad_marks, ensure_ascii=False)).generate(outline),
        AgentOutputError,
    )

    # ------------------------------------------------------------------
    h.section("[6/6] 空大纲保护")
    empty_outline = h.check(
        "构造空大纲",
        lambda: outline.model_copy(update={"chapters": []}),
    )
    if empty_outline is not None:
        h.expect(
            "空大纲无法出题",
            lambda: examiner.generate(empty_outline),
            AgentOutputError,
        )

    # ------------------------------------------------------------------
    if os.environ.get("RUN_LIVE_LLM") == "1":
        h.section("[可选] 真实模型出题")
        live = Examiner()
        live_result = h.check("真实调用生成试卷", lambda: live.generate(outline))
        if live_result is not None:
            h.assert_that(
                "真实试卷默认 5 题", lambda: _eq(len(live_result.public.questions), 5)
            )

    return h.summary()


# ---------------------------------------------------------------------------
def _eq(actual, expected) -> None:
    assert actual == expected, f"期望 {expected!r}，实际 {actual!r}"


def _gt(actual, expected) -> None:
    assert actual > expected, f"期望 > {expected}，实际 {actual}"


def _not_in(needle: str, haystack: str) -> None:
    assert needle not in haystack, f"公开数据中出现了 {needle!r}！"


def _all_true(values) -> None:
    assert all(values), f"存在 False：{values}"


def _assert_consistent(result) -> None:
    result.internal.assert_consistent(result.public)


if __name__ == "__main__":
    sys.exit(main())
