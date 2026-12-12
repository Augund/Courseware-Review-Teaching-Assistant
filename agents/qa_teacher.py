"""答疑老师（Course Tutor）：聊天里继续追问课件内容。

这是第四阶段新增的最小 Agent，只做"基于课件的问答"，不参与大纲/出题/批改。
输出是 Markdown 正文（不是 JSON），因为直接展示给学生看。
"""

from __future__ import annotations

import logging
from typing import Callable

from agents.crewai_runtime import build_crew_runner
from tasks.qa_task import build_qa_prompt

logger = logging.getLogger(__name__)

Runner = Callable[[str, str], str]

ROLE = "Course Tutor"
GOAL = "基于给定课件，用清晰的中文解答学生的追问，不编造课件以外的内容。"
BACKSTORY = (
    "你是一位耐心的课程助教，擅长把抽象概念讲清楚，"
    "并且会明确区分『课件里写的』和『补充说明』。"
)


class QATeacher:
    """课件答疑。"""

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
            raise ValueError("问题不能为空")

        description, expected = build_qa_prompt(question, course_text, history=history)
        text = str(self._get_runner()(description, expected)).strip()
        if not text:
            raise RuntimeError("答疑老师返回了空内容")
        # 去掉模型偶尔加的代码块包裹
        if text.startswith("```") and text.endswith("```"):
            lines = text.splitlines()
            if len(lines) >= 2:
                text = "\n".join(lines[1:-1]).strip()
        return text


__all__ = ["BACKSTORY", "GOAL", "QATeacher", "ROLE"]
