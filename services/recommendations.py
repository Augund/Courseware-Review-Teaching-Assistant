"""复习建议生成（Stage 6）。

刻意做成**确定性规则**而非再来一次 LLM 调用：
  * 建议必须可复现，便于测试与解释；
  * 避免为"总结建议"再付一次 token；
  * 与薄弱点强绑定，不会出现"建议复习 X"但 X 根本没考的情况。

如果将来想接入模型润色，只需在 `build_recommendations` 外面套一层即可，
不影响本模块的契约。
"""

from __future__ import annotations

from models.grading_models import StudyRecommendation, WeakPoint
from models.outline_models import CourseOutline

_PRIORITY_BY_MASTERY = [
    (0.0, 1, "完全没掌握，优先从头重看该知识点的定义与例题。"),
    (0.3, 2, "基础理解有缺口，建议重读定义并做 2-3 道同类基础题。"),
    (0.5, 3, "理解基本到位但细节易错，建议整理易错点后做变式练习。"),
]


def build_recommendations(
    weak_points: list[WeakPoint],
    outline: CourseOutline | None = None,
    *,
    limit: int = 5,
) -> list[StudyRecommendation]:
    """根据薄弱知识点生成按优先级排序的复习建议。"""
    if not weak_points:
        return [
            StudyRecommendation(
                knowledge_point="全部知识点",
                advice="本次测验没有明显薄弱点，建议隔 2-3 天再做一次变式题巩固记忆。",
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
        f"该知识点得分率 {mastery * 100:.0f}%（丢 {weak.lost_marks:g} 分）。"
        + template_advice
    )
    return priority, detail


def _chapter_from_outline(weak: WeakPoint, outline: CourseOutline | None) -> str | None:
    if outline is None:
        return None
    return outline.chapter_of(weak.knowledge_point)


__all__ = ["build_recommendations"]
