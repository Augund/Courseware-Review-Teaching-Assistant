"""Prompt construction for the Grading Teacher's Task.

Used only for **short-answer questions**. Multiple-choice / true-false / fill-in-the-blank are
graded by deterministic rules and do not involve the model, avoiding "scoring without criteria".
"""

from __future__ import annotations

from agents.crewai_runtime import JSON_ONLY_RULE
from models.exam_models import ExamQuestionInternal, ExamQuestionPublic

GRADING_JSON_SCHEMA = """{
  "awarded_marks": 6,
  "grading_status": "correct | partial | incorrect",
  "explanation": "Specific explanation for the student's answer: what is right, what is wrong, why points were deducted",
  "score_basis": "Basis for the score: which rubric item each award corresponds to"
}"""


def build_short_answer_grading_prompt(
    question: ExamQuestionPublic,
    internal: ExamQuestionInternal,
    user_answer: str,
) -> tuple[str, str]:
    """Return (description, expected_output)."""
    points = "\n".join(f"- {p}" for p in internal.scoring_points) or "(No scoring points provided)"

    description = f"""You are the "Grading Teacher"; grade only this one short-answer question.

Grading discipline (must follow):
1. Award points only according to the [Grading Rubric] below; do not invent new criteria.
2. Partial credit by scoring point is allowed; the mark must be between 0 and {question.marks}, with at most one decimal place.
3. If the student did not answer at all, award 0 and set grading_status to incorrect.
4. explanation must specifically point out what the student got right and what was missed; do not just write "incomplete answer".
5. score_basis must map item by item to the grading rubric and explain how the marks were derived.

[Question]
{question.question}

[Standard Answer]
{internal.standard_answer}

[Scoring Points]
{points}

[Grading Rubric]
{internal.grading_rubric}

[Student Answer]
<<<
{user_answer or "(Unanswered)"}
>>>

Full marks: {question.marks}

Output using the following JSON structure:
{GRADING_JSON_SCHEMA}
"""
    expected = "A JSON object containing awarded_marks, grading_status, explanation, and score_basis." + JSON_ONLY_RULE
    return description, expected


__all__ = ["GRADING_JSON_SCHEMA", "build_short_answer_grading_prompt"]
