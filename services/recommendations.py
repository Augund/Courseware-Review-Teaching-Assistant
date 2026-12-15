"""Study recommendation generation (Stage 6).

Deliberately implemented as **deterministic rules** rather than another LLM call:
  * Recommendations must be reproducible, for testing and explainability;
  * Avoids paying another token cost just to "summarize recommendations";
  * Tightly tied to weak points, so it never recommends studying X when X was never tested.

If model-polished wording is wanted later, just wrap `build_recommendations`;
this module's contract stays the same.
"""

from __future__ import annotations

from models.grading_models import StudyRecommendation, WeakPoint
from models.outline_models import CourseOutline

_PRIORITY_BY_MASTERY = [
    (0.0, 1, "Not mastered at all — prioritize re-reading this knowledge point's definitions and worked examples from the start."),
    (0.3, 2, "There are gaps in basic understanding — re-read the definitions and do 2-3 similar basic questions."),
    (0.5, 3, "Understanding is basically there but details are error-prone — organize common mistakes, then do variation practice."),
]


def build_recommendations(
    weak_points: list[WeakPoint],
    outline: CourseOutline | None = None,
    *,
    limit: int = 5,
) -> list[StudyRecommendation]:
    """Generate priority-sorted study recommendations based on weak knowledge points."""
    if not weak_points:
        return [
            StudyRecommendation(
                knowledge_point="All knowledge points",
                advice="This quiz has no obvious weak points. Try variation questions again in 2-3 days to reinforce memory.",
                priority=4,
            )
        ]

    recommendations: list[StudyRecommendation] = []
    for weak in sorted(weak_points, key=lambda w: (w.mastery, -w.lost_marks))[:limit]:
        priority, advice = _advice_for(weak)
        recommendations.append(
            StudyRecommendation(
                knowledge_point=weak.knowledge_point,
                advice=advice,
                priority=priority,
                related_chapter=weak.chapter or _chapter_from_outline(weak, outline),
            )
        )
    return recommendations


def _advice_for(weak: WeakPoint) -> tuple[int, str]:
    mastery = weak.mastery
    template_advice = ""
    priority = 3
    for threshold, level, text in _PRIORITY_BY_MASTERY:
        if mastery >= threshold:
            priority = level
            template_advice = text
    detail = (
        f"This knowledge point's score ratio is {mastery * 100:.0f}% ({weak.lost_marks:g} points lost). "
        + template_advice
    )
    return priority, detail


def _chapter_from_outline(weak: WeakPoint, outline: CourseOutline | None) -> str | None:
    if outline is None:
        return None
    return outline.chapter_of(weak.knowledge_point)


__all__ = ["build_recommendations"]
