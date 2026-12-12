"""Agent 1：Outline Teacher（大纲老师）。

输入：课件抽取出的纯文本
输出：CourseOutline（Pydantic 结构化模型）

实现说明：
  * 用 CrewAI 的 Agent + Task + Crew 执行，角色/目标/背景在这里定义。
  * 输出契约是 JSON 文本，由本地 `extract_json` + Pydantic 校验保证结构，
    不依赖模型的函数调用能力（代理常不支持 tool calling）。
  * runner 可注入，测试时用假数据，不产生 API 调用。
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
    "把课件原文整理成结构清晰、忠实原文的复习大纲，"
    "按章节归纳知识点，标注重要程度，绝不编造课件未提及的内容。"
)
BACKSTORY = (
    "你是一位有十年教学经验的课程助教，擅长从讲义中提炼考点。"
    "你严格遵守『只依据给定材料』的原则，宁可少写也不虚构。"
)

#: 课件文本下限（字符）。太短说明抽取失败，不应继续。
MIN_SOURCE_CHARS = 30


class OutlineTeacher:
    """大纲老师。"""

    def __init__(self, runner: Runner | None = None) -> None:
        self._runner = runner

    # -- 执行器 ----------------------------------------------------------
    def _get_runner(self) -> Runner:
        if self._runner is None:
            self._runner = build_crew_runner(role=ROLE, goal=GOAL, backstory=BACKSTORY)
        return self._runner

    # -- 主流程 ----------------------------------------------------------
    def generate(
        self,
        source_text: str,
        *,
        course_hint: str | None = None,
    ) -> CourseOutline:
        """从课件文本生成结构化大纲。"""
        text = (source_text or "").strip()
        if len(text) < MIN_SOURCE_CHARS:
            raise AgentOutputError(
                f"课件文本过短（{len(text)} 字符 < {MIN_SOURCE_CHARS}），"
                "可能是扫描版 PDF 或解析失败，无法生成大纲。"
            )

        description, expected = build_outline_prompt(text, course_hint=course_hint)
        raw = self._get_runner()(description, expected)
        payload = extract_json(raw)

        if isinstance(payload, list):
            # 兼容模型直接返回章节数组的情况
            payload = {"chapters": payload}
        if not isinstance(payload, dict):
            raise AgentOutputError(f"大纲输出既不是对象也不是数组：{type(payload).__name__}")

        outline = self._parse(payload)
        outline.source_char_count = len(text)

        if outline.is_empty():
            raise AgentOutputError("大纲为空：模型没有识别出任何章节或知识点")
        return outline

    # -- 解析与兜底 ------------------------------------------------------
    def _parse(self, payload: dict) -> CourseOutline:
        try:
            outline = CourseOutline.model_validate(payload)
        except Exception as exc:  # noqa: BLE001 - pydantic ValidationError
            raise AgentOutputError(f"大纲结构校验失败：{exc}") from exc

        # 兜底 1：chapters 为空但有扁平概念列表 → 合成一个章节
        if not outline.chapters and outline.important_concepts:
            outline.chapters = [
                Chapter(
                    title="核心概念",
                    summary="模型未按章节组织，按概念归纳",
                    topics=[
                        Topic(
                            name=concept,
                            importance=ImportanceLevel.MEDIUM,
                        )
                        for concept in outline.important_concepts
                    ],
                )
            ]

        # 兜底 2：知识点名称为空/重复 → 清理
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
            "大纲生成完成：课程=%r 章节=%d 知识点=%d",
            outline.course_name,
            len(outline.chapters),
            len(outline.all_topics()),
        )
        return outline


__all__ = ["GOAL", "MIN_SOURCE_CHARS", "OutlineTeacher", "ROLE"]
