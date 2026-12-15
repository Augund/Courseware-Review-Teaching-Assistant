"""Phase 3 · Examiner tests (offline).

Run: python -m tests.test_exam_agent

Key checks: the public paper never contains answers; internal and public papers are strictly consistent.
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
    h = Harness("Phase 3 · Examiner")

    outline = h.check(
        "Prepare outline",
        lambda: OutlineTeacher(runner=outline_runner).generate(SAMPLE_TEXT),
    )
    if outline is None:
        return h.summary()

    examiner = Examiner(runner=exam_runner)

    # ------------------------------------------------------------------
    h.section("[1/6] Defaults to 5 questions")
    result = h.check("generate() returns ExamResult", lambda: examiner.generate(outline))
    if result is None:
        return h.summary()

    h.assert_that("Default question count is 5", lambda: _eq(len(result.public.questions), 5))
    h.assert_that(
        "Covers all four question types",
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
    h.assert_that("Total marks = sum of questions (50)", lambda: _eq(result.public.total_marks, 50.0))
    h.assert_that(
        "Chapter and knowledge point are filled in",
        lambda: _all_true([bool(q.knowledge_point) for q in result.public.questions]),
    )

    # ------------------------------------------------------------------
    h.section("[2/6] Public paper contains no answers (core security requirement)")
    public_json = json.dumps(result.public_payload(), ensure_ascii=False)
    for leaked in ("standard_answer", "grading_rubric", "scoring_points", "accepted_answers"):
        h.assert_that(
            f"Public data does not contain {leaked}",
            lambda leaked=leaked: _not_in(leaked, public_json),
        )
    h.assert_that(
        "Public data contains no answer text (spot check)",
        lambda: _not_in("同一进程内的线程共享地址空间", public_json),
    )

    # Every visible question field is inside the whitelist
    allowed = {
        "question_id", "question_type", "question", "options",
        "marks", "chapter", "knowledge_point", "difficulty",
    }
    h.assert_that(
        "Each question has only whitelist fields",
        lambda: _all_true(
            set(q) <= allowed for q in result.public_payload()["questions"]
        ),
    )

    # ------------------------------------------------------------------
    h.section("[3/6] Internal paper is complete")
    h.assert_that("Internal question count = public question count", lambda: _eq(len(result.internal.questions), 5))
    h.assert_that(
        "Every question has a standard answer",
        lambda: _all_true(bool(q.standard_answer.strip()) for q in result.internal.questions),
    )
    h.assert_that(
        "Every question has a grading rubric",
        lambda: _all_true(bool(q.grading_rubric.strip()) for q in result.internal.questions),
    )
    h.assert_that(
        "Short-answer question has scoring points",
        lambda: _gt(len(result.internal.by_id("q5").scoring_points), 0),
    )
    h.assert_that(
        "Public and internal question ids match",
        lambda: _assert_consistent(result),
    )

    # ------------------------------------------------------------------
    h.section("[4/6] User configurable")
    small = h.check(
        "Checks count when 3 questions are requested",
        lambda: examiner.generate(
            outline,
            ExamSettings(question_count=3),
            strict_count=False,
        ),
    )
    if small is not None:
        h.assert_that(
            "strict_count=False keeps all questions",
            lambda: _eq(len(small.public.questions), 5),
        )

    h.expect(
        "Errors when the count mismatches and strict_count=True",
        lambda: examiner.generate(outline, ExamSettings(question_count=3)),
        AgentOutputError,
    )

    # ------------------------------------------------------------------
    h.section("[5/6] Invalid output is rejected")
    missing_rubric = json.loads(json.dumps(EXAM_PAYLOAD))
    del missing_rubric["questions"][0]["grading_rubric"]
    h.expect(
        "Rejects generation when the grading rubric is missing",
        lambda: Examiner(runner=lambda d, e: json.dumps(missing_rubric, ensure_ascii=False)).generate(outline),
        AgentOutputError,
    )

    missing_answer = json.loads(json.dumps(EXAM_PAYLOAD))
    del missing_answer["questions"][1]["standard_answer"]
    h.expect(
        "Rejects generation when the standard answer is missing",
        lambda: Examiner(runner=lambda d, e: json.dumps(missing_answer, ensure_ascii=False)).generate(outline),
        AgentOutputError,
    )

    no_options = json.loads(json.dumps(EXAM_PAYLOAD))
    no_options["questions"][0]["options"] = []
    h.expect(
        "Rejects generation when a multiple-choice question has no options",
        lambda: Examiner(runner=lambda d, e: json.dumps(no_options, ensure_ascii=False)).generate(outline),
        AgentOutputError,
    )

    bad_marks = json.loads(json.dumps(EXAM_PAYLOAD))
    bad_marks["questions"][0]["marks"] = 0
    h.expect(
        "Rejects generation when marks are 0",
        lambda: Examiner(runner=lambda d, e: json.dumps(bad_marks, ensure_ascii=False)).generate(outline),
        AgentOutputError,
    )

    # ------------------------------------------------------------------
    h.section("[6/6] Empty outline protection")
    empty_outline = h.check(
        "Construct an empty outline",
        lambda: outline.model_copy(update={"chapters": []}),
    )
    if empty_outline is not None:
        h.expect(
            "Cannot generate an exam from an empty outline",
            lambda: examiner.generate(empty_outline),
            AgentOutputError,
        )

    # ------------------------------------------------------------------
    if os.environ.get("RUN_LIVE_LLM") == "1":
        h.section("[optional] Real model exam generation")
        live = Examiner()
        live_result = h.check("Generate an exam with a real model", lambda: live.generate(outline))
        if live_result is not None:
            h.assert_that(
                "Real exam defaults to 5 questions", lambda: _eq(len(live_result.public.questions), 5)
            )

    return h.summary()


# ---------------------------------------------------------------------------
def _eq(actual, expected) -> None:
    assert actual == expected, f"Expected {expected!r}, got {actual!r}"


def _gt(actual, expected) -> None:
    assert actual > expected, f"Expected > {expected}, got {actual}"


def _not_in(needle: str, haystack: str) -> None:
    assert needle not in haystack, f"Public data contains {needle!r}!"


def _all_true(values) -> None:
    assert all(values), f"Contains False: {values}"


def _assert_consistent(result) -> None:
    result.internal.assert_consistent(result.public)


if __name__ == "__main__":
    sys.exit(main())
