"""review_records 表的访问：一次复习的完整产出。

所有结构化产物存 jsonb：
  course_outline / exam_questions / standard_answers / grading_rubrics /
  user_answers / grading_results / weak_knowledge_points

第三阶段的 CrewAI Flow 会直接调用这里的 save/update，不需要改表结构。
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

#: 允许写入的 jsonb 字段
JSONB_FIELDS = (
    "course_outline",
    "exam_questions",
    "standard_answers",
    "grading_rubrics",
    "user_answers",
    "grading_results",
    "weak_knowledge_points",
    # 第三阶段新增（0003 迁移）
    "exam_settings",
    "public_exam_data",
    "internal_exam_data",
    "recommendations",
    "flow_state",
)

#: 允许写入的标量字段
SCALAR_FIELDS = (
    "total_score",
    "status",
    "file_id",
    "session_id",
    # 第三阶段新增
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
    """确保能被 Postgres jsonb 接受，并且体积可控。"""
    if value is None:
        return None
    if not isinstance(value, (dict, list, str, int, float, bool)):
        raise ValidationError(
            f"{field} 必须是 dict/list/标量，收到 {type(value).__name__}"
        )
    try:
        encoded = json.dumps(value, ensure_ascii=False)
    except (TypeError, ValueError) as exc:
        raise ValidationError(f"{field} 无法序列化为 JSON：{exc}") from exc
    if len(encoded) > 8 * 1024 * 1024:
        raise ValidationError(f"{field} 序列化后超过 8MB，拒绝写入")
    return value


def _validate_total_score(value: Any) -> float | None:
    if value is None:
        return None
    try:
        score = float(value)
    except (TypeError, ValueError) as exc:
        raise ValidationError(f"total_score 必须是数字，收到 {value!r}") from exc
    if score < 0:
        raise ValidationError("total_score 不能为负数")
    return round(score, 2)


def _validate_status(value: Any) -> str:
    status = require_text(value, "status", max_len=32)
    if status not in REVIEW_STATUSES:
        raise ValidationError(f"status 不合法：{status!r}，允许：{sorted(REVIEW_STATUSES)}")
    return status


def _assert_session_owned(session_id: str | None, owner_id: str) -> None:
    if session_id is None:
        return
    if get_session(session_id, owner_id, include_deleted=True) is None:
        raise NotFoundError(f"会话不存在或不属于该 owner：{session_id}")


def save_review_record(
    owner_id: str,
    session_id: str | None = None,
    *,
    file_id: str | None = None,
    status: str = "draft",
    total_score: float | None = None,
    **jsonb_fields: Any,
) -> dict[str, Any]:
    """新建一条复习记录。

    jsonb 字段可传 course_outline=..., exam_questions=[...] 等；
    未传的字段由数据库默认值填充，不会被写成 null。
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
            f"save_review_record 收到未知字段：{', '.join(sorted(unknown))}；"
            f"可用 jsonb 字段：{', '.join(JSONB_FIELDS)}"
        )
    for field_name, value in jsonb_fields.items():
        payload[field_name] = _json_safe(value, field_name)

    return insert_row(REVIEW_TABLE, payload, "保存复习记录")


def get_review_record(
    owner_id: str,
    *,
    review_id: str | None = None,
    session_id: str | None = None,
) -> dict[str, Any] | None:
    """取单条复习记录。

    优先按 review_id；否则按 session_id 取该会话最新的一条。
    """
    owner_id = require_text(owner_id, "owner_id", max_len=128)

    if review_id is not None:
        review_id = require_uuid(review_id, "review_id")
        return fetch_one(
            REVIEW_TABLE,
            {"id": review_id, "owner_id": owner_id},
            "查询复习记录",
        )

    if session_id is None:
        raise ValidationError("get_review_record 需要 review_id 或 session_id 之一")

    session_id = require_uuid(session_id, "session_id")
    rows = fetch_rows(
        REVIEW_TABLE,
        {"session_id": session_id, "owner_id": owner_id},
        "查询会话的复习记录",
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
    """列出复习记录，用于历史列表页。"""
    owner_id = require_text(owner_id, "owner_id", max_len=128)
    match: dict[str, Any] = {"owner_id": owner_id}
    if session_id is not None:
        match["session_id"] = require_uuid(session_id, "session_id")
    return fetch_rows(
        REVIEW_TABLE,
        match,
        "列出复习记录",
        order_by="created_at",
        descending=True,
        limit=max(1, min(int(limit), 200)),
    )


def update_review_record(owner_id: str, review_id: str, **fields: Any) -> dict[str, Any]:
    """增量更新复习记录（Flow 每推进一步就调用一次）。"""
    owner_id = require_text(owner_id, "owner_id", max_len=128)
    review_id = require_uuid(review_id, "review_id")
    payload = whitelist_fields(fields, UPDATABLE_FIELDS, "更新复习记录")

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
        "更新复习记录",
    )
    if not rows:
        raise NotFoundError(f"复习记录不存在或不属于该 owner：{review_id}")
    return rows[0]


def create_review(
    owner_id: str,
    *,
    session_id: str | None = None,
    file_id: str | None = None,
    **fields: Any,
) -> dict[str, Any]:
    """第三阶段入口：创建一条复习记录（支持 0003 迁移新增的全部字段）。

    与第一阶段的 save_review_record 并存：那个函数保持原样不动（已通过测试），
    这个函数面向 Flow，字段集更完整。
    """
    owner_id = require_text(owner_id, "owner_id", max_len=128)
    payload: dict[str, Any] = {"owner_id": owner_id}

    if session_id is not None:
        session_id = require_uuid(session_id, "session_id")
        _assert_session_owned(session_id, owner_id)
        payload["session_id"] = session_id
    if file_id is not None:
        payload["file_id"] = require_uuid(file_id, "file_id")

    cleaned = whitelist_fields(fields, UPDATABLE_FIELDS, "创建复习记录")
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

    return insert_row(REVIEW_TABLE, payload, "创建复习记录")


def _validate_percent(value: Any) -> float | None:
    if value is None:
        return None
    try:
        percent = float(value)
    except (TypeError, ValueError) as exc:
        raise ValidationError(f"percent_score 必须是数字，收到 {value!r}") from exc
    if percent < 0 or percent > 100:
        raise ValidationError(f"percent_score 必须落在 0-100，收到 {percent}")
    return round(percent, 2)


#: 与 0003 迁移的 CHECK 约束保持一致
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
            f"current_stage 不合法：{stage!r}，允许：{sorted(REVIEW_STAGES)}"
        )
    return stage


def delete_review_record(owner_id: str, review_id: str) -> bool:
    """物理删除一条复习记录（测试清理用）。"""
    owner_id = require_text(owner_id, "owner_id", max_len=128)
    review_id = require_uuid(review_id, "review_id")
    return delete_rows(
        REVIEW_TABLE,
        {"id": review_id, "owner_id": owner_id},
        "删除复习记录",
    ) > 0


def attempt_summary(row: dict[str, Any]) -> dict[str, Any]:
    """把复习记录压成「历史测验」列表项（只含展示字段）。

    不返回任何题目内容或标准答案；UI 需要查看时再按 review_id 读取。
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
