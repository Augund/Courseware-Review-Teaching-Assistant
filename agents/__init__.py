"""agents package: three CrewAI agents (Outline Teacher / Examiner / Grading Teacher).

Importing this package does not import crewai; crewai is loaded lazily only when a task is
actually executed, so unit tests can inject a fake runner with zero API calls.
"""

from agents.examiner import Examiner  # noqa: F401
from agents.grading_teacher import GradingTeacher  # noqa: F401
from agents.outline_teacher import OutlineTeacher  # noqa: F401

__all__ = ["Examiner", "GradingTeacher", "OutlineTeacher"]
