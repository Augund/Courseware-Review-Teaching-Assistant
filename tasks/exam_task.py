"""Prompt construction for the Examiner's Task.

Key point: the model must provide questions and answers in the **same JSON**, which local code
then splits into public / internal. This guarantees questions and answers always correspond,
avoiding mismatches from two separate calls.
"""

from __future__ import annotations

from agents.crewai_runtime import JSON_ONLY_RULE
from models.exam_models import ExamSettings, QuestionType
from models.outline_models import CourseOutline

_TYPE_LABEL = {
    QuestionType.MULTIPLE_CHOICE: "multiple_choice (4 options, only one correct)",
    QuestionType.TRUE_FALSE: "true_false (true/false question; answer is True/False)",
    QuestionType.FILL_IN_BLANK: "fill_in_blank (fill in the blank; use ___ for the blank)",
    QuestionType.SHORT_ANSWER: "short_answer (short answer; requires a point-by-point response)",
}

EXAM_JSON_SCHEMA = """{
  "exam_title": "Quiz title",
  "questions": [
    {
      "question_id": "q1",
      "question_type": "multiple_choice | true_false | fill_in_blank | short_answer",
      "question": "Question text",
      "options": ["A. ...", "B. ...", "C. ...", "D. ..."],
      "marks": 10,
      "chapter": "Chapter the question belongs to",
      "knowledge_point": "The knowledge point name from the outline",
      "difficulty": "easy | medium | hard",
      "standard_answer": "Standard answer (choice: the option letter; true/false: True/False; fill-in: the answer; short answer: key points)",
      "accepted_answers": ["Other acceptable equivalent answers"],
      "scoring_points": ["Scoring point 1 for short answers", "Scoring point 2"],
      "grading_rubric": "Grading rubric: conditions for full marks, partial credit, and deductions"
    }
  ]
}"""


def build_exam_prompt(outline: CourseOutline, settings: ExamSettings) -> tuple[str, str]:
    """Return (description, expected_output)."""
    types = ", ".join(_TYPE_LABEL[t] for t in settings.question_types)
    outline_text = outline.model_dump_json(indent=1)

    description = f"""You are the "Examiner", writing a quiz from the given outline.

Requirements:
1. Write {settings.question_count} questions in total, at difficulty {settings.difficulty.value}.
2. Allowed question types: {types}
3. Questions must cover different knowledge points from the outline, prioritizing importance=high points.
4. Only test content that appears in the outline; do not introduce knowledge outside it.
5. knowledge_point must exactly match a knowledge point name in the outline (so weak points can be aggregated later).
6. The sum of each question's marks is the raw total; marks per question may differ but must be positive integers.
7. scoring_points are meaningful only for short answers; other question types may use an empty array.
8. grading_rubric must clearly state "what earns full marks and what earns partial credit" for the grading teacher
   to follow strictly; do not just write "score by standard answer".

[Outline JSON]
<<<
{outline_text}
>>>

Output using the following JSON structure (field names must match exactly):
{EXAM_JSON_SCHEMA}
"""
    expected = (
        f"A JSON object whose questions array has exactly {settings.question_count} items, "
        "each containing question text, type, marks, standard answer, and grading rubric." + JSON_ONLY_RULE
    )
    return description, expected


__all__ = ["EXAM_JSON_SCHEMA", "build_exam_prompt"]
