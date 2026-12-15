"""Phase 3 · Outline Teacher tests (offline, zero API calls).

Run: python -m tests.test_outline_agent
Optional real-model smoke test: RUN_LIVE_LLM=1 python -m tests.test_outline_agent
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agents.crewai_runtime import AgentOutputError, extract_json  # noqa: E402
from agents.outline_teacher import OutlineTeacher  # noqa: E402
from models.outline_models import ImportanceLevel  # noqa: E402
from tests.fakes import OUTLINE_PAYLOAD, SAMPLE_TEXT, outline_runner  # noqa: E402
from tests.harness import Harness  # noqa: E402


def main() -> int:
    h = Harness("Phase 3 · Outline Teacher")

    # ------------------------------------------------------------------
    h.section("[1/5] Normal generation")
    teacher = OutlineTeacher(runner=outline_runner)
    outline = h.check("generate() returns CourseOutline", lambda: teacher.generate(SAMPLE_TEXT))
    if outline is None:
        return h.summary()

    h.assert_that("Course name parsed correctly", lambda: _eq(outline.course_name, "操作系统"))
    h.assert_that("Chapter count is 3", lambda: _eq(len(outline.chapters), 3))
    h.assert_that("Knowledge point count is 4", lambda: _eq(len(outline.all_topics()), 4))
    h.assert_that(
        "source_char_count is recorded",
        lambda: _gt(outline.source_char_count, len(SAMPLE_TEXT) - 10),
    )

    # ------------------------------------------------------------------
    h.section("[2/5] Importance normalization")
    h.assert_that(
        "Chinese '重要' is normalized to high",
        lambda: _eq(
            _topic(outline, "时间片轮转").importance, ImportanceLevel.HIGH
        ),
    )
    h.assert_that(
        "'high' stays high",
        lambda: _eq(_topic(outline, "进程状态").importance, ImportanceLevel.HIGH),
    )
    h.assert_that(
        "'medium' stays medium",
        lambda: _eq(_topic(outline, "进程与线程的区别").importance, ImportanceLevel.MEDIUM),
    )

    # ------------------------------------------------------------------
    h.section("[3/5] Definition and knowledge point queries")
    definitions = outline.all_definitions()
    h.assert_that("Extracted 1 definition", lambda: _eq(len(definitions), 1))
    h.assert_that("Definition term keeps original wording", lambda: _eq(definitions[0].term, "操作系统"))
    h.assert_that(
        "chapter_of() can look up the chapter",
        lambda: _eq(outline.chapter_of("进程状态"), "第 2 章 进程与线程"),
    )
    h.assert_that(
        "knowledge_points() returns a deduplicated list",
        lambda: _eq(len(outline.knowledge_points()), 4),
    )

    # ------------------------------------------------------------------
    h.section("[4/5] Errors and fallbacks")
    h.expect(
        "Rejects generation when the courseware is too short",
        lambda: teacher.generate("太短了"),
        AgentOutputError,
    )
    h.expect(
        "Empty outline is deemed invalid",
        lambda: OutlineTeacher(runner=lambda d, e: json.dumps({"course_name": "x", "chapters": []})).generate(SAMPLE_TEXT),
        AgentOutputError,
    )

    # Flat-concept fallback: chapters is empty but important_concepts exists
    flat = json.dumps(
        {"course_name": "扁平课程", "chapters": [], "important_concepts": ["A", "B"]},
        ensure_ascii=False,
    )
    flat_outline = h.check(
        "Falls back to important_concepts when chapters is empty",
        lambda: OutlineTeacher(runner=lambda d, e: flat).generate(SAMPLE_TEXT),
    )
    if flat_outline is not None:
        h.assert_that("At least 1 chapter after the fallback", lambda: _gt(len(flat_outline.chapters), 0))

    # Duplicate knowledge point deduplication
    dup_payload = json.loads(json.dumps(OUTLINE_PAYLOAD))
    dup_payload["chapters"].append(
        {
            "title": "重复章节",
            "topics": [{"name": "进程状态", "key_points": [], "importance": "low"}],
        }
    )
    dup_outline = h.check(
        "Duplicate knowledge points are deduplicated",
        lambda: OutlineTeacher(runner=lambda d, e: json.dumps(dup_payload, ensure_ascii=False)).generate(SAMPLE_TEXT),
    )
    if dup_outline is not None:
        h.assert_that("Still 4 knowledge points", lambda: _eq(len(dup_outline.all_topics()), 4))

    # ------------------------------------------------------------------
    h.section("[5/5] JSON extraction robustness")
    h.check(
        "Parses JSON with explanatory text",
        lambda: _eq(extract_json('好的，结果如下：{"a": 1} 希望有帮助')["a"], 1),
    )
    h.check(
        "Parses ```json code blocks",
        lambda: _eq(extract_json('```json\n{"a": 2}\n```')["a"], 2),
    )
    h.check(
        "Parses JSON with nested brackets",
        lambda: _eq(extract_json('{"a": {"b": [1, 2]}}')["a"]["b"][1], 2),
    )
    h.expect("Empty output is rejected", lambda: extract_json(""), AgentOutputError)
    h.expect("Non-JSON is rejected", lambda: extract_json("这里没有结构化数据"), AgentOutputError)

    # ------------------------------------------------------------------
    if os.environ.get("RUN_LIVE_LLM") == "1":
        h.section("[optional] Real model smoke test")
        live = OutlineTeacher()
        result = h.check("Calls CrewAI with a real model to generate an outline", lambda: live.generate(SAMPLE_TEXT))
        if result is not None:
            h.assert_that("Real outline is non-empty", lambda: _gt(len(result.all_topics()), 0))

    return h.summary()


# ---------------------------------------------------------------------------
def _topic(outline, name: str):
    for topic in outline.all_topics():
        if topic.name == name:
            return topic
    raise AssertionError(f"Could not find knowledge point {name}")


def _eq(actual, expected) -> None:
    assert actual == expected, f"Expected {expected!r}, got {actual!r}"


def _gt(actual, expected) -> None:
    assert actual > expected, f"Expected > {expected}, got {actual}"


if __name__ == "__main__":
    sys.exit(main())
