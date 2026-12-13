"""成绩报告界面。

本模块只做数据形状转换，真正的排版在 `ui.components.render_report_view()`。

返回值约定：
  "retake"      —— 重新出一套题（服务层会新建测验记录）
  "retake_weak" —— 只练错题（同样新建测验记录）
  None

输入约定：
  * `report` 来自 `services.review_service.to_public_report()`，
    只含公开试卷快照 + 逐题批改结果，不包含内部试卷对象；
  * `exam` / `answers` 可选，用于在报告里保留原题目文字与选项。
"""

from __future__ import annotations

from typing import Any

from ui.components import build_question_review_rows, render_report_view


def render_report(
    report: Any,
    *,
    review_id: str,
    answers: dict[str, str] | None = None,
    read_only_reason: str | None = None,
) -> str | None:
    """渲染成绩报告并返回用户选择。"""
    if isinstance(report, dict):
        view = dict(report)
    else:
        view = _legacy_view(report, answers)

    exam = view.get("exam")
    grades = view.get("grades") or {}
    view["rows"] = build_question_review_rows(
        exam, answers or view.get("answers"), grades
    )

    return render_report_view(
        view,
        key_prefix=review_id,
        read_only_reason=read_only_reason,
    )


def _legacy_view(report: Any, answers: dict[str, str] | None) -> dict[str, Any]:
    """兼容直接用 GradingReport 渲染的调用方（报告中只有批改结果）。

    不会凭空生成题目；题目需由调用方传入公开试卷快照（`to_public_report`）。
    """
    grades = {
        grade.question_id: grade.model_dump(mode="json")
        for grade in getattr(report, "grades", []) or []
    }
    counts: dict[str, int] = {"correct": 0, "partial": 0, "incorrect": 0, "unanswered": 0}
    for grade in getattr(report, "grades", []) or []:
        key = grade.grading_status.value
        counts[key] = counts.get(key, 0) + 1

    return {
        "exam": {"exam_id": getattr(report, "exam_id", ""), "questions": []},
        "grades": grades,
        "answers": answers or {},
        "percent_score": getattr(report, "percent_score", None),
        "awarded_total": getattr(report, "awarded_total", None),
        "raw_total": getattr(report, "raw_total", None),
        "weak_points": [
            w.model_dump(mode="json") for w in getattr(report, "weak_points", []) or []
        ],
        "recommendations": [
            r.model_dump(mode="json")
            for r in getattr(report, "recommendations", []) or []
        ],
        "counts": counts,
    }


__all__ = ["render_report"]
