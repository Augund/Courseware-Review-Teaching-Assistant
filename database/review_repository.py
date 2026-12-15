"""Data access for the review_records table: the full output of one review.

All structured artifacts are stored as jsonb:
  course_outline / exam_questions / standard_answers / grading_rubrics /
  user_answers / grading_results / weak_knowledge_points

Phase 3's CrewAI Flow calls save/update here directly, with no table schema changes needed.
"""

from __future__ import annotations

import json
from typing import Any, Mapping

from database.chat_repository import get_session
from database.supabase_client import (
    NotFoundError,
    ValidationError,
    delete_rows,
    fetch_one,
    fetch_rows,
    insert_row,
    require_text,
    require_uuid,
    update_rows,
    whitelist_fields,
)

REVIEW_TABLE = "review_records"

#: jsonb fields allowed to be written
JSONB_FIELDS = (
    "course_outline",
    "exam_questions",
    "standard_answers",
    "grading_rubrics",
    "user_answers",
    "grading_results",
    "weak_knowledge_points",
    # Added in Phase 3 (0003 migration)
    "exam_settings",
    "public_exam_data",
    "internal_exam_data",
    "recommendations",
    "flow_state",
)

#: scalar fields allowed to be written
SCALAR_FIELDS = (
    "total_score",
    "status",
    "file_id",
    "session_id",
    # Added in Phase 3
    "percent_score",
    "current_stage",
    "extracted_text",
)

UPDATABLE_FIELDS = JSONB_FIELDS + SCALAR_FIELDS

REVIEW_STATUSES = {
    "draft",
    "outline_ready",
    "quiz_ready",
    "awaiting_answers",
    "graded",
    "completed",
    "failed",
}


def _json_safe(value: Any, field: str) -> Any:
    """Ensure the value is accepted by Postgres jsonb and its size is bounded."""
    if value is None:
        return None
    if not isinstance(value, (dict, list, str, int, float, bool)):
        raise ValidationError(
            f"{field} must be dict/list/scalar; got {type(value).__name__}"
        )
    try:
        encoded = json.dumps(value, ensure_ascii=False)
    except (TypeError, ValueError) as exc:
        raise ValidationError(f"{field} cannot be serialized to JSON: {exc}") from exc
    if len(encoded) > 8 * 1024 * 1024:
        raise ValidationError(f"{field} exceeds 8MB after serialization; refusing to write")
    return value


def _validate_total_score(value: Any) -> float | None:
    if value is None:
        return None
    try:
        score = float(value)
    except (TypeError, ValueError) as exc:
        raise ValidationError(f"total_score must be a number; got {value!r}") from exc
    if score < 0:
        raise ValidationError("total_score must not be negative")
    return round(score, 2)


def _validate_status(value: Any) -> str:
    status = require_text(value, "status", max_len=32)
    if status not in REVIEW_STATUSES:
        raise ValidationError(f"Invalid status: {status!r}; allowed: {sorted(REVIEW_STATUSES)}")
    return status


def _assert_session_owned(session_id: str | None, owner_id: str) -> None:
    if session_id is None:
        return
    if get_session(session_id, owner_id, include_deleted=True) is None:
        raise NotFoundError(f"The session does not exist or does not belong to this owner: {session_id}")


def save_review_record(
    owner_id: str,
    session_id: str | None = None,
    *,
    file_id: str | None = None,
    status: str = "draft",
    total_score: float | None = None,
    **jsonb_fields: Any,
) -> dict[str, Any]:
    """Create a new review record.

    jsonb fields can be passed as course_outline=..., exam_questions=[...], etc.;
    omitted fields are filled by database defaults and are not written as null.
    """
    owner_id = require_text(owner_id, "owner_id", max_len=128)
    payload: dict[str, Any] = {
        "owner_id": owner_id,
        "status": _validate_status(status),
    }

    if session_id is not None:
        session_id = require_uuid(session_id, "session_id")
        _assert_session_owned(session_id, owner_id)
        payload["session_id"] = session_id

    if file_id is not None:
        payload["file_id"] = require_uuid(file_id, "file_id")

    if total_score is not None:
        payload["total_score"] = _validate_total_score(total_score)

    unknown = set(jsonb_fields) - set(JSONB_FIELDS)
    if unknown:
        raise ValidationError(
            f"save_review_record received unknown fields: {', '.join(sorted(unknown))}; "
            f"available jsonb fields: {', '.join(JSONB_FIELDS)}"
        )
    for field_name, value in jsonb_fields.items():
        payload[field_name] = _json_safe(value, field_name)

    return insert_row(REVIEW_TABLE, payload, "save review record")


def get_review_record(
    owner_id: str,
    *,
    review_id: str | None = None,
    session_id: str | None = None,
) -> dict[str, Any] | None:
    """Get a single review record.

    Prefers review_id; otherwise gets the latest one for the session_id.
    """
    owner_id = require_text(owner_id, "owner_id", max_len=128)

    if review_id is not None:
        review_id = require_uuid(review_id, "review_id")
        return fetch_one(
            REVIEW_TABLE,
            {"id": review_id, "owner_id": owner_id},
            "query review record",
        )

    if session_id is None:
        raise ValidationError("get_review_record needs either review_id or session_id")

    session_id = require_uuid(session_id, "session_id")
    rows = fetch_rows(
        REVIEW_TABLE,
        {"session_id": session_id, "owner_id": owner_id},
        "query the session's review record",
        order_by="created_at",
        descending=True,
        limit=1,
    )
    return rows[0] if rows else None


def list_review_records(
    owner_id: str,
    *,
    session_id: str | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """List review records, for the history list page."""
    owner_id = require_text(owner_id, "owner_id", max_len=128)
    match: dict[str, Any] = {"owner_id": owner_id}
    if session_id is not None:
        match["session_id"] = require_uuid(session_id, "session_id")
    return fetch_rows(
        REVIEW_TABLE,
        match,
        "list review records",
        order_by="created_at",
        descending=True,
        limit=max(1, min(int(limit), 200)),
    )


def update_review_record(owner_id: str, review_id: str, **fields: Any) -> dict[str, Any]:
    """Incrementally update a review record (called once per Flow step)."""
    owner_id = require_text(owner_id, "owner_id", max_len=128)
    review_id = require_uuid(review_id, "review_id")
    payload = whitelist_fields(fields, UPDATABLE_FIELDS, "update review record")

    for field_name in JSONB_FIELDS:
        if field_name in payload:
            payload[field_name] = _json_safe(payload[field_name], field_name)

    if "total_score" in payload:
        payload["total_score"] = _validate_total_score(payload["total_score"])
    if "percent_score" in payload and payload["percent_score"] is not None:
        payload["percent_score"] = _validate_percent(payload["percent_score"])
    if "current_stage" in payload:
        payload["current_stage"] = _validate_stage(payload["current_stage"])
    if "status" in payload:
        payload["status"] = _validate_status(payload["status"])
    if "file_id" in payload and payload["file_id"] is not None:
        payload["file_id"] = require_uuid(payload["file_id"], "file_id")
    if "session_id" in payload and payload["session_id"] is not None:
        payload["session_id"] = require_uuid(payload["session_id"], "session_id")
        _assert_session_owned(payload["session_id"], owner_id)

    rows = update_rows(
        REVIEW_TABLE,
        payload,
        {"id": review_id, "owner_id": owner_id},
        "update review record",
    )
    if not rows:
        raise NotFoundError(f"The review record does not exist or does not belong to this owner: {review_id}")
    return rows[0]


def create_review(
    owner_id: str,
    *,
    session_id: str | None = None,
    file_id: str | None = None,
    **fields: Any,
) -> dict[str, Any]:
    """Phase 3 entry point: create a review record (supports all fields added by the 0003 migration).

    Coexists with Phase 1's save_review_record: that function is left untouched (already tested),
    while this one targets the Flow and has a more complete field set.
    """
    owner_id = require_text(owner_id, "owner_id", max_len=128)
    payload: dict[str, Any] = {"owner_id": owner_id}

    if session_id is not None:
        session_id = require_uuid(session_id, "session_id")
        _assert_session_owned(session_id, owner_id)
        payload["session_id"] = session_id
    if file_id is not None:
        payload["file_id"] = require_uuid(file_id, "file_id")

    cleaned = whitelist_fields(fields, UPDATABLE_FIELDS, "create review record")
    for field_name in JSONB_FIELDS:
        if field_name in cleaned:
            cleaned[field_name] = _json_safe(cleaned[field_name], field_name)
    if "status" in cleaned:
        cleaned["status"] = _validate_status(cleaned["status"])
    if "percent_score" in cleaned and cleaned["percent_score"] is not None:
        cleaned["percent_score"] = _validate_percent(cleaned["percent_score"])
    if "current_stage" in cleaned:
        cleaned["current_stage"] = _validate_stage(cleaned["current_stage"])
    payload.update(cleaned)

    return insert_row(REVIEW_TABLE, payload, "create review record")


def _validate_percent(value: Any) -> float | None:
    if value is None:
        return None
    try:
        percent = float(value)
    except (TypeError, ValueError) as exc:
        raise ValidationError(f"percent_score must be a number; got {value!r}") from exc
    if percent < 0 or percent > 100:
        raise ValidationError(f"percent_score must be in 0-100; got {percent}")
    return round(percent, 2)


#: Kept in sync with the CHECK constraint of the 0003 migration
REVIEW_STAGES = {
    "idle",
    "outline",
    "awaiting_outline_confirm",
    "exam",
    "awaiting_answers",
    "grading",
    "recommendation",
    "completed",
    "failed",
}


def _validate_stage(value: Any) -> str:
    stage = require_text(value, "current_stage", max_len=32)
    if stage not in REVIEW_STAGES:
        raise ValidationError(
            f"Invalid current_stage: {stage!r}; allowed: {sorted(REVIEW_STAGES)}"
        )
    return stage


def delete_review_record(owner_id: str, review_id: str) -> bool:
    """Physically delete a review record (for test cleanup)."""
    owner_id = require_text(owner_id, "owner_id", max_len=128)
    review_id = require_uuid(review_id, "review_id")
    return delete_rows(
        REVIEW_TABLE,
        {"id": review_id, "owner_id": owner_id},
        "delete review record",
    ) > 0


def attempt_summary(row: dict[str, Any]) -> dict[str, Any]:
    """Compress a review record into a "quiz history" list item (display fields only).

    Returns no question content or standard answers; the UI reads by review_id when it needs to view them.
    """
    public_exam = row.get("public_exam_data") or {}
    questions = public_exam.get("questions") or row.get("exam_questions") or []
    return {
        "review_id": row.get("id"),
        "session_id": row.get("session_id"),
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
        "status": row.get("status"),
        "current_stage": row.get("current_stage"),
        "attempt_no": int(row.get("attempt_no") or 1),
        "question_count": len(questions),
        "total_marks": public_exam.get("total_marks"),
        "title": public_exam.get("title"),
        "percent_score": (
            float(row["percent_score"]) if row.get("percent_score") is not None else None
        ),
        "has_answers": bool(row.get("user_answers")),
    }


__all__ = [
    "JSONB_FIELDS",
    "REVIEW_STAGES",
    "REVIEW_STATUSES",
    "attempt_summary",
    "create_review",
    "save_review_record",
    "get_review_record",
    "list_review_records",
    "update_review_record",
    "delete_review_record",
]
