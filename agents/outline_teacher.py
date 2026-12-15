"""Agent 1: Outline Teacher.

Input: plain text extracted from the courseware
Output: CourseOutline (structured Pydantic model)

Implementation notes:
  * Executed with CrewAI's Agent + Task + Crew; the role/goal/backstory are defined here.
  * The output contract is JSON text, with structure guaranteed by local `extract_json` + Pydantic
    validation, independent of the model's function-calling ability (proxies often lack tool calling).
  * The runner is injectable, so tests use fake data with no API calls.
"""

from __future__ import annotations

import logging
from typing import Callable

from agents.crewai_runtime import (
    AgentOutputError,
    build_crew_runner,
    extract_json,
)
from models.outline_models import Chapter, CourseOutline, ImportanceLevel, Topic
from tasks.outline_task import build_outline_prompt

logger = logging.getLogger(__name__)

Runner = Callable[[str, str], str]

ROLE = "Outline Teacher"
GOAL = (
    "Turn the raw courseware text into a clear, well-structured study outline that stays faithful to the source, "
    "organizing knowledge points by chapter, marking importance, and never inventing content not mentioned in the courseware."
)
BACKSTORY = (
    "You are a course teaching assistant with ten years of teaching experience, skilled at extracting exam points from lecture notes. "
    "You strictly follow the principle of 'relying only on the given material' — better to write less than to fabricate."
)

#: Minimum courseware text length (characters). Anything shorter means extraction failed and should not continue.
MIN_SOURCE_CHARS = 30


class OutlineTeacher:
    """The outline teacher."""

    def __init__(self, runner: Runner | None = None) -> None:
        self._runner = runner

    # -- runner ----------------------------------------------------------
    def _get_runner(self) -> Runner:
        if self._runner is None:
            self._runner = build_crew_runner(role=ROLE, goal=GOAL, backstory=BACKSTORY)
        return self._runner

    # -- main flow -------------------------------------------------------
    def generate(
        self,
        source_text: str,
        *,
        course_hint: str | None = None,
    ) -> CourseOutline:
        """Generate a structured outline from the courseware text."""
        text = (source_text or "").strip()
        if len(text) < MIN_SOURCE_CHARS:
            raise AgentOutputError(
                f"The courseware text is too short ({len(text)} chars < {MIN_SOURCE_CHARS}); "
                "it may be a scanned PDF or failed extraction, so no outline can be generated."
            )

        description, expected = build_outline_prompt(text, course_hint=course_hint)
        raw = self._get_runner()(description, expected)
        payload = extract_json(raw)

        if isinstance(payload, list):
            # Tolerate models returning the chapter array directly
            payload = {"chapters": payload}
        if not isinstance(payload, dict):
            raise AgentOutputError(f"Outline output is neither an object nor an array: {type(payload).__name__}")

        outline = self._parse(payload)
        outline.source_char_count = len(text)

        if outline.is_empty():
            raise AgentOutputError("The outline is empty: the model did not identify any chapters or knowledge points")
        return outline

    # -- parsing and fallbacks ------------------------------------------
    def _parse(self, payload: dict) -> CourseOutline:
        try:
            outline = CourseOutline.model_validate(payload)
        except Exception as exc:  # noqa: BLE001 - pydantic ValidationError
            raise AgentOutputError(f"Outline structure validation failed: {exc}") from exc

        # Fallback 1: chapters is empty but a flat concept list exists -> synthesize one chapter
        if not outline.chapters and outline.important_concepts:
            outline.chapters = [
                Chapter(
                    title="Core Concepts",
                    summary="The model did not organize by chapter; grouped by concept",
                    topics=[
                        Topic(
                            name=concept,
                            importance=ImportanceLevel.MEDIUM,
                        )
                        for concept in outline.important_concepts
                    ],
                )
            ]

        # Fallback 2: knowledge point names empty/duplicated -> clean up
        cleaned_chapters = []
        seen: set[str] = set()
        for chapter in outline.chapters:
            topics: list[Topic] = []
            for topic in chapter.topics:
                name = (topic.name or "").strip()
                if not name or name in seen:
                    continue
                seen.add(name)
                topics.append(topic)
            if topics:
                chapter.topics = topics
                cleaned_chapters.append(chapter)
        outline.chapters = cleaned_chapters

        logger.info(
            "Outline generated: course=%r chapters=%d topics=%d",
            outline.course_name,
            len(outline.chapters),
            len(outline.all_topics()),
        )
        return outline


__all__ = ["GOAL", "MIN_SOURCE_CHARS", "OutlineTeacher", "ROLE"]
