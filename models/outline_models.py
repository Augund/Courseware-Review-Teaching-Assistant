"""大纲老师的结构化输出模型。"""

from __future__ import annotations

from enum import Enum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator


class ImportanceLevel(str, Enum):
    """知识点重要程度。"""

    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


class Definition(BaseModel):
    """课件中的定义。"""

    model_config = ConfigDict(extra="ignore")

    term: str = Field(..., min_length=1, description="术语（尽量保留原文）")
    definition: str = Field(..., min_length=1)
    chapter: str | None = None


class Topic(BaseModel):
    """章节下的一个主题/知识点。"""

    model_config = ConfigDict(extra="ignore")

    name: str = Field(..., min_length=1)
    key_points: list[str] = Field(default_factory=list)
    definitions: list[Definition] = Field(default_factory=list)
    important_concepts: list[str] = Field(default_factory=list)
    importance: ImportanceLevel = ImportanceLevel.MEDIUM

    @field_validator("importance", mode="before")
    @classmethod
    def _normalize_importance(cls, value: Any) -> Any:
        if isinstance(value, str):
            lowered = value.strip().lower()
            if lowered in {"high", "重要", "核心", "重点"}:
                return ImportanceLevel.HIGH
            if lowered in {"low", "次要", "了解"}:
                return ImportanceLevel.LOW
            if lowered in {"medium", "中等", "一般"}:
                return ImportanceLevel.MEDIUM
        return value


class Chapter(BaseModel):
    """课程章节。"""

    model_config = ConfigDict(extra="ignore")

    title: str = Field(..., min_length=1)
    summary: str | None = None
    topics: list[Topic] = Field(default_factory=list)


class CourseOutline(BaseModel):
    """大纲老师的完整输出。"""

    model_config = ConfigDict(extra="ignore")

    course_name: str = Field(default="未命名课程", min_length=1)
    chapters: list[Chapter] = Field(default_factory=list)
    # 兼容"扁平知识点"口径：有些模型倾向于不按章节分组
    important_concepts: list[str] = Field(default_factory=list)
    key_points: list[str] = Field(default_factory=list)
    source_char_count: int = 0

    # -- 查询辅助 --------------------------------------------------------
    def all_topics(self) -> list[Topic]:
        return [topic for chapter in self.chapters for topic in chapter.topics]

    def all_definitions(self) -> list[Definition]:
        defs: list[Definition] = []
        for chapter in self.chapters:
            for topic in chapter.topics:
                defs.extend(topic.definitions)
        return defs

    def knowledge_points(self) -> list[str]:
        """去重后的知识点名称列表（供出题与批改引用）。"""
        names: list[str] = []
        for topic in self.all_topics():
            if topic.name not in names:
                names.append(topic.name)
        return names

    def chapter_of(self, knowledge_point: str) -> str | None:
        for chapter in self.chapters:
            for topic in chapter.topics:
                if topic.name == knowledge_point:
                    return chapter.title
        return None

    def is_empty(self) -> bool:
        return not self.all_topics() and not self.important_concepts

    def subset(self, knowledge_points: list[str]) -> "CourseOutline":
        """只保留指定知识点的子大纲（用于"错题重练"）。

        找不到的知识点会被忽略；若一个都没匹配上，返回空大纲。
        """
        wanted = {k for k in knowledge_points if k}
        chapters: list[Chapter] = []
        for chapter in self.chapters:
            topics = [t for t in chapter.topics if t.name in wanted]
            if topics:
                chapters.append(
                    Chapter(title=chapter.title, summary=chapter.summary, topics=topics)
                )
        return CourseOutline(
            course_name=self.course_name,
            chapters=chapters,
            important_concepts=[c for c in self.important_concepts if c in wanted],
            key_points=list(self.key_points),
            source_char_count=self.source_char_count,
        )


__all__ = ["Chapter", "CourseOutline", "Definition", "ImportanceLevel", "Topic"]
