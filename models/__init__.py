"""Pydantic domain models: shared conventions for Phase 3.

All models must be JSON-serializable, because they are stored in Supabase (jsonb) and
deserialized to recover state after a Flow restart.
"""

from models.flow_state import ReviewFlowState, ReviewStage  # noqa: F401
from models.grading_models import (  # noqa: F401
    GradingReport,
    GradingStatus,
    QuestionGrade,
    StudyRecommendation,
    WeakPoint,
)
from models.exam_models import (  # noqa: F401
    Difficulty,
    ExamInternalData,
    ExamPublicData,
    ExamQuestionInternal,
    ExamQuestionPublic,
    ExamSettings,
    QuestionType,
)
from models.outline_models import (  # noqa: F401
    Chapter,
    CourseOutline,
    Definition,
    ImportanceLevel,
    Topic,
)

__all__ = [
    "Chapter",
    "CourseOutline",
    "Definition",
    "Difficulty",
    "ExamInternalData",
    "ExamPublicData",
    "ExamQuestionInternal",
    "ExamQuestionPublic",
    "ExamSettings",
    "GradingReport",
    "GradingStatus",
    "ImportanceLevel",
    "QuestionGrade",
    "QuestionType",
    "ReviewFlowState",
    "ReviewStage",
    "StudyRecommendation",
    "Topic",
    "WeakPoint",
]
