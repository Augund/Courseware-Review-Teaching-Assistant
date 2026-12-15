"""Phase 3 · Grading Teacher tests (offline).

Run: python -m tests.test_grading_agent

Coverage:
  Test 7  Rule-based grading of multiple-choice / true-false / fill-in-the-blank
  Test 8  Short-answer grading
  Test 9  Short-answer partial credit
  Test 10 100-point conversion (raw total 50)
  Test 11 Weak knowledge point identification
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
    h = Harness("Phase 3 · Grading Teacher")

    # Setup: real Examiner + fake runner to get public/internal
    outline = OutlineTeacher(runner=outline_runner).generate(SAMPLE_TEXT)
    exam = Examiner(runner=exam_runner).generate(outline)
    public, internal = exam.public, exam.internal
    grader = GradingTeacher(runner=make_grading_runner(awarded=6.0, status="partial"))

    # ------------------------------------------------------------------
    h.section("[Test 7] Objective question rule-based grading")
    q1 = public.questions[0]
    i1 = internal.by_id("q1")

    h.assert_that(
        "Multiple choice: correct letter → full marks",
        lambda: _eq(grade_multiple_choice(q1, i1, "D").awarded_marks, 10.0),
    )
    h.assert_that(
        "Multiple choice: option text written out → full marks",
        lambda: _eq(grade_multiple_choice(q1, i1, "编译").awarded_marks, 10.0),
    )
    h.assert_that(
        "Multiple choice: written as 'A. 就绪' form → marked wrong",
        lambda: _eq(grade_multiple_choice(q1, i1, "A. 就绪").awarded_marks, 0.0),
    )
    h.assert_that(
        "Multiple choice: wrong answer → 0 marks",
        lambda: _eq(grade_multiple_choice(q1, i1, "A").awarded_marks, 0.0),
    )

    q3 = public.questions[2]
    i3 = internal.by_id("q3")
    for answer in ("对", "正确", "True", "√", "T"):
        h.check(
            f"True/False accepts {answer!r}",
            lambda answer=answer: _eq(grade_true_false(q3, i3, answer).awarded_marks, 10.0),
        )
    h.assert_that(
        "True/False: wrong answer → 0 marks",
        lambda: _eq(grade_true_false(q3, i3, "错").awarded_marks, 0.0),
    )
    h.assert_that(
        "True/False: unrecognized answer → 0 marks with an explanation",
        lambda: _gt(len(grade_true_false(q3, i3, "不知道").explanation), 5),
    )

    q4 = public.questions[3]
    i4 = internal.by_id("q4")
    for answer in ("时间片轮转", " 时间片轮转 ", "Round Robin", "RR"):
        h.check(
            f"Fill-in-the-blank accepts {answer!r}",
            lambda answer=answer: _eq(grade_fill_in_blank(q4, i4, answer).awarded_marks, 10.0),
        )
    h.assert_that(
        "Fill-in-the-blank: wrong answer → 0 marks",
        lambda: _eq(grade_fill_in_blank(q4, i4, "先来先服务").awarded_marks, 0.0),
    )

    # ------------------------------------------------------------------
    h.section("[Tests 8/9] Short-answer grading and partial credit")
    report = h.check(
        "grade() grades the whole paper",
        lambda: grader.grade(public, internal, SAMPLE_ANSWERS, outline=outline),
    )
    if report is None:
        return h.summary()

    q5_grade = _grade_of(report, "q5")
    h.assert_that("Short answer gets 6 marks (partial)", lambda: _eq(q5_grade.awarded_marks, 6.0))
    h.assert_that(
        "Short-answer status is partial",
        lambda: _eq(q5_grade.grading_status, GradingStatus.PARTIAL),
    )
    h.assert_that(
        "Short answer has a score basis",
        lambda: _gt(len(q5_grade.score_basis or ""), 5),
    )
    h.assert_that(
        "Short answer has an explanation of mistakes",
        lambda: _gt(len(q5_grade.explanation), 5),
    )
    h.assert_that(
        "Grading source is marked llm",
        lambda: _eq(report.graded_by["q5"], "llm"),
    )
    h.assert_that(
        "Objective question is marked rule",
        lambda: _eq(report.graded_by["q1"], "rule"),
    )

    # Short-answer over-full marks are clamped
    greedy = GradingTeacher(runner=lambda d, e: json.dumps(
        {"awarded_marks": 99, "grading_status": "correct", "explanation": "x", "score_basis": "y"}
    ))
    greedy_report = greedy.grade(public, internal, SAMPLE_ANSWERS)
    h.assert_that(
        "Model over-award is clamped to full marks",
        lambda: _eq(_grade_of(greedy_report, "q5").awarded_marks, 10.0),
    )

    # Fallback when model grading fails
    broken = GradingTeacher(runner=lambda d, e: "不是 JSON")
    broken_report = broken.grade(public, internal, SAMPLE_ANSWERS)
    h.assert_that(
        "On grading failure, marks 0 and suggests manual review",
        lambda: _eq(_grade_of(broken_report, "q5").awarded_marks, 0.0),
    )
    h.assert_that(
        "Grading failure is marked llm_failed",
        lambda: _eq(broken_report.graded_by["q5"], "llm_failed"),
    )

    # ------------------------------------------------------------------
    h.section("[Test 10] 100-point conversion")
    h.assert_that("Raw total is 50", lambda: _eq(report.raw_total, 50.0))
    # q1=10, q2=0, q3=10, q4=10, q5=6
    h.assert_that("Awarded total is 36", lambda: _eq(report.awarded_total, 36.0))
    h.assert_that("Percent score is 72", lambda: _eq(report.percent_score, 72.0))
    h.assert_that(
        "percent_of computes correctly",
        lambda: _eq(percent_of(36, 50), 72.0),
    )
    h.assert_that("percent_of handles division by zero", lambda: _eq(percent_of(0, 0), 0.0))
    h.assert_that("percent_of caps at 100", lambda: _eq(percent_of(200, 100), 100.0))

    # Works for different full-mark totals too
    h.assert_that(
        "7 out of 10 converts to 70",
        lambda: _eq(percent_of(7, 10), 70.0),
    )
    h.assert_that(
        "11 out of 33 converts to 33.33",
        lambda: _eq(percent_of(11, 33), 33.33),
    )

    # ------------------------------------------------------------------
    h.section("[Test 11] Weak knowledge point identification")
    weak_names = [w.knowledge_point for w in report.weak_points]
    h.assert_that(
        "'进程与线程的区别' is identified as a weak point",
        lambda: _contains(weak_names, "进程与线程的区别"),
    )
    h.assert_that(
        "Fully correct '进程状态' is not a weak point",
        lambda: _not_contains(weak_names, "进程状态"),
    )
    h.assert_that(
        "Fully correct '时间片轮转' is not a weak point",
        lambda: _not_contains(weak_names, "时间片轮转"),
    )
    weak = next(w for w in report.weak_points if w.knowledge_point == "进程与线程的区别")
    # This knowledge point has 3 questions (q2 multiple choice 10 + q3 true/false 10 + q5 short answer 10 = 30 marks), awarded 0+10+6=16
    h.assert_that("Weak point score ratio is 16/30", lambda: _eq(weak.mastery, 0.5333))
    h.assert_that("Weak point lost 14 marks", lambda: _eq(weak.lost_marks, 14.0))

    h.assert_that(
        "Generated study recommendations",
        lambda: _gt(len(report.recommendations), 0),
    )
    h.assert_that(
        "Recommendations include the weak knowledge point",
        lambda: _contains([r.knowledge_point for r in report.recommendations], "进程与线程的区别"),
    )

    # ------------------------------------------------------------------
    h.section("[Additional] Unanswered and normalization")
    h.assert_that(
        "Unanswered counts as 0 marks",
        lambda: _eq(grader.grade(public, internal, {}).awarded_total, 0.0),
    )
    h.assert_that(
        "Unanswered status is unanswered",
        lambda: _eq(
            grader.grade(public, internal, {}).grades[0].grading_status,
            GradingStatus.UNANSWERED,
        ),
    )
    h.assert_that(
        "normalize handles full-width characters and whitespace",
        lambda: _eq(normalize("（Ａ. 就绪） "), "a就绪"),
    )

    # ------------------------------------------------------------------
    if os.environ.get("RUN_LIVE_LLM") == "1":
        h.section("[optional] Real model grading")
        live = GradingTeacher()
        live_report = h.check(
            "Grade short answers with a real model",
            lambda: live.grade(public, internal, SAMPLE_ANSWERS, outline=outline),
        )
        if live_report is not None:
            h.assert_that(
                "Real grading percent score is between 0 and 100",
                lambda: _between(live_report.percent_score, 0, 100),
            )

    return h.summary()


# ---------------------------------------------------------------------------
def _grade_of(report, question_id: str):
    for grade in report.grades:
        if grade.question_id == question_id:
            return grade
    raise AssertionError(f"Could not find the grading result for question {question_id}")


def _eq(actual, expected) -> None:
    assert actual == expected, f"Expected {expected!r}, got {actual!r}"


def _gt(actual, expected) -> None:
    assert actual > expected, f"Expected > {expected}, got {actual}"


def _contains(items, value) -> None:
    assert value in items, f"{value!r} is not in {items}"


def _not_contains(items, value) -> None:
    assert value not in items, f"{value!r} should not appear in {items}"


def _between(value, low, high) -> None:
    assert low <= value <= high, f"{value} is not in [{low}, {high}]"


if __name__ == "__main__":
    sys.exit(main())
