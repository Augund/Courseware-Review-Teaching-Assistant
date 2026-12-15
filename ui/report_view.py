"""Score report UI.

This module only reshapes data; the actual layout is in `ui.components.render_report_view()`.

Return value contract:
  "retake"      — generate a new quiz (the service layer creates a new quiz record)
  "retake_weak" — practice mistakes only (also creates a new quiz record)
  None

Input contract:
  * `report` comes from `services.review_service.to_public_report()`, containing only the public exam snapshot
    and per-question grading results, never the internal exam object;
  * `exam` / `answers` are optional, used to keep the original question text and options in the report.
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
    """Render the score report and return the user's choice."""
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
    """Compatibility for callers that render a GradingReport directly (the report then has only grading results).

    Questions are not fabricated; the caller must pass the public exam snapshot (`to_public_report`).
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
