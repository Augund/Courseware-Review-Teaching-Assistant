"""第三阶段 · 大纲老师测试（离线，零 API 调用）。

运行：python -m tests.test_outline_agent
可选真实模型冒烟：RUN_LIVE_LLM=1 python -m tests.test_outline_agent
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
    h = Harness("第三阶段 · 大纲老师")

    # ------------------------------------------------------------------
    h.section("[1/5] 正常生成")
    teacher = OutlineTeacher(runner=outline_runner)
    outline = h.check("generate() 返回 CourseOutline", lambda: teacher.generate(SAMPLE_TEXT))
    if outline is None:
        return h.summary()

    h.assert_that("课程名解析正确", lambda: _eq(outline.course_name, "操作系统"))
    h.assert_that("章节数为 3", lambda: _eq(len(outline.chapters), 3))
    h.assert_that("知识点数为 4", lambda: _eq(len(outline.all_topics()), 4))
    h.assert_that(
        "source_char_count 已记录",
        lambda: _gt(outline.source_char_count, len(SAMPLE_TEXT) - 10),
    )

    # ------------------------------------------------------------------
    h.section("[2/5] 重要程度归一化")
    h.assert_that(
        "中文「重要」被归一化为 high",
        lambda: _eq(
            _topic(outline, "时间片轮转").importance, ImportanceLevel.HIGH
        ),
    )
    h.assert_that(
        "「high」保持 high",
        lambda: _eq(_topic(outline, "进程状态").importance, ImportanceLevel.HIGH),
    )
    h.assert_that(
        "「medium」保持 medium",
        lambda: _eq(_topic(outline, "进程与线程的区别").importance, ImportanceLevel.MEDIUM),
    )

    # ------------------------------------------------------------------
    h.section("[3/5] 定义与知识点查询")
    definitions = outline.all_definitions()
    h.assert_that("提取到 1 条定义", lambda: _eq(len(definitions), 1))
    h.assert_that("定义术语保留原文", lambda: _eq(definitions[0].term, "操作系统"))
    h.assert_that(
        "chapter_of() 能反查章节",
        lambda: _eq(outline.chapter_of("进程状态"), "第 2 章 进程与线程"),
    )
    h.assert_that(
        "knowledge_points() 返回去重列表",
        lambda: _eq(len(outline.knowledge_points()), 4),
    )

    # ------------------------------------------------------------------
    h.section("[4/5] 异常与兜底")
    h.expect(
        "课件过短时拒绝生成",
        lambda: teacher.generate("太短了"),
        AgentOutputError,
    )
    h.expect(
        "空大纲被判为无效",
        lambda: OutlineTeacher(runner=lambda d, e: json.dumps({"course_name": "x", "chapters": []})).generate(SAMPLE_TEXT),
        AgentOutputError,
    )

    # 扁平概念兜底：chapters 为空但有 important_concepts
    flat = json.dumps(
        {"course_name": "扁平课程", "chapters": [], "important_concepts": ["A", "B"]},
        ensure_ascii=False,
    )
    flat_outline = h.check(
        "chapters 为空时用 important_concepts 兜底",
        lambda: OutlineTeacher(runner=lambda d, e: flat).generate(SAMPLE_TEXT),
    )
    if flat_outline is not None:
        h.assert_that("兜底后至少 1 章", lambda: _gt(len(flat_outline.chapters), 0))

    # 重复知识点去重
    dup_payload = json.loads(json.dumps(OUTLINE_PAYLOAD))
    dup_payload["chapters"].append(
        {
            "title": "重复章节",
            "topics": [{"name": "进程状态", "key_points": [], "importance": "low"}],
        }
    )
    dup_outline = h.check(
        "重复知识点被去重",
        lambda: OutlineTeacher(runner=lambda d, e: json.dumps(dup_payload, ensure_ascii=False)).generate(SAMPLE_TEXT),
    )
    if dup_outline is not None:
        h.assert_that("知识点仍为 4 个", lambda: _eq(len(dup_outline.all_topics()), 4))

    # ------------------------------------------------------------------
    h.section("[5/5] JSON 提取稳健性")
    h.check(
        "能解析带解释文字的 JSON",
        lambda: _eq(extract_json('好的，结果如下：{"a": 1} 希望有帮助')["a"], 1),
    )
    h.check(
        "能解析 ```json 代码块",
        lambda: _eq(extract_json('```json\n{"a": 2}\n```')["a"], 2),
    )
    h.check(
        "能解析含嵌套括号的 JSON",
        lambda: _eq(extract_json('{"a": {"b": [1, 2]}}')["a"]["b"][1], 2),
    )
    h.expect("空输出被拒绝", lambda: extract_json(""), AgentOutputError)
    h.expect("非 JSON 被拒绝", lambda: extract_json("这里没有结构化数据"), AgentOutputError)

    # ------------------------------------------------------------------
    if os.environ.get("RUN_LIVE_LLM") == "1":
        h.section("[可选] 真实模型冒烟测试")
        live = OutlineTeacher()
        result = h.check("真实调用 CrewAI 生成大纲", lambda: live.generate(SAMPLE_TEXT))
        if result is not None:
            h.assert_that("真实大纲非空", lambda: _gt(len(result.all_topics()), 0))

    return h.summary()


# ---------------------------------------------------------------------------
def _topic(outline, name: str):
    for topic in outline.all_topics():
        if topic.name == name:
            return topic
    raise AssertionError(f"找不到知识点 {name}")


def _eq(actual, expected) -> None:
    assert actual == expected, f"期望 {expected!r}，实际 {actual!r}"


def _gt(actual, expected) -> None:
    assert actual > expected, f"期望 > {expected}，实际 {actual}"


if __name__ == "__main__":
    sys.exit(main())
