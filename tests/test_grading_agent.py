"""第三阶段 · 批改老师测试（离线）。

运行：python -m tests.test_grading_agent

覆盖：
  测试 7  选择题/判断题/填空题的规则批改
  测试 8  简答题批改
  测试 9  简答题部分得分
  测试 10 百分制换算（原始总分 50）
  测试 11 薄弱知识点识别
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agents.examiner import Examiner  # noqa: E402
from agents.grading_teacher import GradingTeacher  # noqa: E402
from agents.outline_teacher import OutlineTeacher  # noqa: E402
from models.exam_models import ExamInternalData, ExamPublicData, QuestionType  # noqa: E402
from models.grading_models import GradingStatus, percent_of  # noqa: E402
from services.grading_rules import (  # noqa: E402
    grade_fill_in_blank,
    grade_multiple_choice,
    grade_true_false,
    normalize,
)
from tests.fakes import (  # noqa: E402
    EXAM_PAYLOAD,
    SAMPLE_ANSWERS,
    SAMPLE_TEXT,
    exam_runner,
    make_grading_runner,
    outline_runner,
)
from tests.harness import Harness  # noqa: E402


def main() -> int:
    h = Harness("第三阶段 · 批改老师")

    # 准备：真实 Examiner + 假 runner，得到 public/internal
    outline = OutlineTeacher(runner=outline_runner).generate(SAMPLE_TEXT)
    exam = Examiner(runner=exam_runner).generate(outline)
    public, internal = exam.public, exam.internal
    grader = GradingTeacher(runner=make_grading_runner(awarded=6.0, status="partial"))

    # ------------------------------------------------------------------
    h.section("[测试 7] 客观题规则批改")
    q1 = public.questions[0]
    i1 = internal.by_id("q1")

    h.assert_that(
        "选择题选对字母 → 满分",
        lambda: _eq(grade_multiple_choice(q1, i1, "D").awarded_marks, 10.0),
    )
    h.assert_that(
        "选择题写选项原文 → 满分",
        lambda: _eq(grade_multiple_choice(q1, i1, "编译").awarded_marks, 10.0),
    )
    h.assert_that(
        "选择题写「A. 就绪」形式 → 判错",
        lambda: _eq(grade_multiple_choice(q1, i1, "A. 就绪").awarded_marks, 0.0),
    )
    h.assert_that(
        "选择题选错 → 0 分",
        lambda: _eq(grade_multiple_choice(q1, i1, "A").awarded_marks, 0.0),
    )

    q3 = public.questions[2]
    i3 = internal.by_id("q3")
    for answer in ("对", "正确", "True", "√", "T"):
        h.check(
            f"判断题接受 {answer!r}",
            lambda answer=answer: _eq(grade_true_false(q3, i3, answer).awarded_marks, 10.0),
        )
    h.assert_that(
        "判断题答错 → 0 分",
        lambda: _eq(grade_true_false(q3, i3, "错").awarded_marks, 0.0),
    )
    h.assert_that(
        "判断题无法识别 → 0 分且给出说明",
        lambda: _gt(len(grade_true_false(q3, i3, "不知道").explanation), 5),
    )

    q4 = public.questions[3]
    i4 = internal.by_id("q4")
    for answer in ("时间片轮转", " 时间片轮转 ", "Round Robin", "RR"):
        h.check(
            f"填空题接受 {answer!r}",
            lambda answer=answer: _eq(grade_fill_in_blank(q4, i4, answer).awarded_marks, 10.0),
        )
    h.assert_that(
        "填空题答错 → 0 分",
        lambda: _eq(grade_fill_in_blank(q4, i4, "先来先服务").awarded_marks, 0.0),
    )

    # ------------------------------------------------------------------
    h.section("[测试 8/9] 简答题批改与部分得分")
    report = h.check(
        "grade() 完成整卷批改",
        lambda: grader.grade(public, internal, SAMPLE_ANSWERS, outline=outline),
    )
    if report is None:
        return h.summary()

    q5_grade = _grade_of(report, "q5")
    h.assert_that("简答题得 6 分（部分分）", lambda: _eq(q5_grade.awarded_marks, 6.0))
    h.assert_that(
        "简答题状态为 partial",
        lambda: _eq(q5_grade.grading_status, GradingStatus.PARTIAL),
    )
    h.assert_that(
        "简答题有得分依据",
        lambda: _gt(len(q5_grade.score_basis or ""), 5),
    )
    h.assert_that(
        "简答题有错误解释",
        lambda: _gt(len(q5_grade.explanation), 5),
    )
    h.assert_that(
        "批改来源标记为 llm",
        lambda: _eq(report.graded_by["q5"], "llm"),
    )
    h.assert_that(
        "客观题标记为 rule",
        lambda: _eq(report.graded_by["q1"], "rule"),
    )

    # 简答题满分上限被钳制
    greedy = GradingTeacher(runner=lambda d, e: json.dumps(
        {"awarded_marks": 99, "grading_status": "correct", "explanation": "x", "score_basis": "y"}
    ))
    greedy_report = greedy.grade(public, internal, SAMPLE_ANSWERS)
    h.assert_that(
        "模型给的超满分被钳制到满分",
        lambda: _eq(_grade_of(greedy_report, "q5").awarded_marks, 10.0),
    )

    # 模型批改失败时的兜底
    broken = GradingTeacher(runner=lambda d, e: "不是 JSON")
    broken_report = broken.grade(public, internal, SAMPLE_ANSWERS)
    h.assert_that(
        "批改失败时记 0 分并提示人工复核",
        lambda: _eq(_grade_of(broken_report, "q5").awarded_marks, 0.0),
    )
    h.assert_that(
        "批改失败有 llm_failed 标记",
        lambda: _eq(broken_report.graded_by["q5"], "llm_failed"),
    )

    # ------------------------------------------------------------------
    h.section("[测试 10] 百分制换算")
    h.assert_that("原始总分为 50", lambda: _eq(report.raw_total, 50.0))
    # q1=10, q2=0, q3=10, q4=10, q5=6
    h.assert_that("实际得分为 36", lambda: _eq(report.awarded_total, 36.0))
    h.assert_that("百分制分数为 72", lambda: _eq(report.percent_score, 72.0))
    h.assert_that(
        "percent_of 计算正确",
        lambda: _eq(percent_of(36, 50), 72.0),
    )
    h.assert_that("percent_of 处理除零", lambda: _eq(percent_of(0, 0), 0.0))
    h.assert_that("percent_of 封顶 100", lambda: _eq(percent_of(200, 100), 100.0))

    # 不同满分也能正确换算
    h.assert_that(
        "10 分制的 7 分折算 70",
        lambda: _eq(percent_of(7, 10), 70.0),
    )
    h.assert_that(
        "33 分制的 11 分折算 33.33",
        lambda: _eq(percent_of(11, 33), 33.33),
    )

    # ------------------------------------------------------------------
    h.section("[测试 11] 薄弱知识点识别")
    weak_names = [w.knowledge_point for w in report.weak_points]
    h.assert_that(
        "「进程与线程的区别」被识别为薄弱点",
        lambda: _contains(weak_names, "进程与线程的区别"),
    )
    h.assert_that(
        "全对的「进程状态」不算薄弱点",
        lambda: _not_contains(weak_names, "进程状态"),
    )
    h.assert_that(
        "全对的「时间片轮转」不算薄弱点",
        lambda: _not_contains(weak_names, "时间片轮转"),
    )
    weak = next(w for w in report.weak_points if w.knowledge_point == "进程与线程的区别")
    # 该知识点共 3 题（q2 选择题 10 + q3 判断 10 + q5 简答 10 = 30 分），得 0+10+6=16
    h.assert_that("薄弱点得分率为 16/30", lambda: _eq(weak.mastery, 0.5333))
    h.assert_that("薄弱点丢了 14 分", lambda: _eq(weak.lost_marks, 14.0))

    h.assert_that(
        "生成了复习建议",
        lambda: _gt(len(report.recommendations), 0),
    )
    h.assert_that(
        "建议包含薄弱知识点",
        lambda: _contains([r.knowledge_point for r in report.recommendations], "进程与线程的区别"),
    )

    # ------------------------------------------------------------------
    h.section("[附加] 未作答与归一化")
    h.assert_that(
        "未作答记为 0 分",
        lambda: _eq(grader.grade(public, internal, {}).awarded_total, 0.0),
    )
    h.assert_that(
        "未作答状态为 unanswered",
        lambda: _eq(
            grader.grade(public, internal, {}).grades[0].grading_status,
            GradingStatus.UNANSWERED,
        ),
    )
    h.assert_that(
        "normalize 处理全角与空白",
        lambda: _eq(normalize("（Ａ. 就绪） "), "a就绪"),
    )

    # ------------------------------------------------------------------
    if os.environ.get("RUN_LIVE_LLM") == "1":
        h.section("[可选] 真实模型批改")
        live = GradingTeacher()
        live_report = h.check(
            "真实批改简答题",
            lambda: live.grade(public, internal, SAMPLE_ANSWERS, outline=outline),
        )
        if live_report is not None:
            h.assert_that(
                "真实批改百分制在 0-100 之间",
                lambda: _between(live_report.percent_score, 0, 100),
            )

    return h.summary()


# ---------------------------------------------------------------------------
def _grade_of(report, question_id: str):
    for grade in report.grades:
        if grade.question_id == question_id:
            return grade
    raise AssertionError(f"找不到题目 {question_id} 的批改结果")


def _eq(actual, expected) -> None:
    assert actual == expected, f"期望 {expected!r}，实际 {actual!r}"


def _gt(actual, expected) -> None:
    assert actual > expected, f"期望 > {expected}，实际 {actual}"


def _contains(items, value) -> None:
    assert value in items, f"{value!r} 不在 {items} 中"


def _not_contains(items, value) -> None:
    assert value not in items, f"{value!r} 不应该出现在 {items} 中"


def _between(value, low, high) -> None:
    assert low <= value <= high, f"{value} 不在 [{low}, {high}]"


if __name__ == "__main__":
    sys.exit(main())
