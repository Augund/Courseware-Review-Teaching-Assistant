"""Course Tutor: follow-up questions about the courseware in chat.

This is the minimal Agent added in Phase 4; it only does "courseware-grounded Q&A" and does not
participate in outlining / exam generation / grading. It outputs Markdown text (not JSON)
because it is shown directly to the student.
"""

from __future__ import annotations

import logging
from typing import Callable

from agents.crewai_runtime import build_crew_runner
from tasks.qa_task import build_qa_prompt

logger = logging.getLogger(__name__)

Runner = Callable[[str, str], str]

ROLE = "Course Tutor"
GOAL = "Answer students' follow-up questions clearly in English based on the given courseware, without inventing content beyond it."
BACKSTORY = (
    "You are a patient course teaching assistant, skilled at explaining abstract concepts clearly, "
    "and you clearly distinguish between 'what the courseware says' and 'supplementary notes'."
)


class QATeacher:
    """Courseware Q&A."""

    def __init__(self, runner: Runner | None = None) -> None:
        self._runner = runner

    def _get_runner(self) -> Runner:
        if self._runner is None:
            self._runner = build_crew_runner(role=ROLE, goal=GOAL, backstory=BACKSTORY)
        return self._runner

    def answer(
        self,
        question: str,
        course_text: str,
        *,
        history: list[dict] | None = None,
    ) -> str:
        question = (question or "").strip()
        if not question:
            raise ValueError("The question must not be empty")

        description, expected = build_qa_prompt(question, course_text, history=history)
        text = str(self._get_runner()(description, expected)).strip()
        if not text:
            raise RuntimeError("The course tutor returned an empty response")
        # Strip code-fence wrapping the model occasionally adds
        if text.startswith("```") and text.endswith("```"):
            lines = text.splitlines()
            if len(lines) >= 2:
                text = "\n".join(lines[1:-1]).strip()
        return text


__all__ = ["BACKSTORY", "GOAL", "QATeacher", "ROLE"]
