"""agents 包：三个 CrewAI Agent（Outline Teacher / Examiner / Grading Teacher）。

导入本包不会触发 crewai 的导入；crewai 只在真正执行任务时才延迟加载，
这样单元测试可以注入假 runner，零 API 调用。
"""

from agents.examiner import Examiner  # noqa: F401
from agents.grading_teacher import GradingTeacher  # noqa: F401
from agents.outline_teacher import OutlineTeacher  # noqa: F401

__all__ = ["Examiner", "GradingTeacher", "OutlineTeacher"]
