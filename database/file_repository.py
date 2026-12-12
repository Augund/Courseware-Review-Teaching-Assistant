"""uploaded_files 表的访问：课件元数据。

文件本体在 Supabase Storage 私有桶；本模块只关心元数据。
上传/下载/删除的顺序约定见 storage/file_storage.py 的模块说明。
"""

from __future__ import annotations

from typing import Any

from config.settings import ALLOWED_EXTENSIONS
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

FILE_TABLE = "uploaded_files"

UPDATABLE_FIELDS = ("original_filename", "session_id", "file_type", "file_size", "extracted_text")

MAX_FILE_SIZE_BYTES = 50 * 1024 * 1024  # 与 schema.sql 的 check 保持一致


def _validate_file_type(file_type: str) -> str:
    ext = require_text(file_type, "file_type", max_len=10).lower().lstrip(".")
    if ext not in ALLOWED_EXTENSIONS:
        raise ValidationError(
            f"file_type 不合法：{ext!r}，允许：{sorted(ALLOWED_EXTENSIONS)}"
        )
    return ext


def create_file_record(
    owner_id: str,
    original_filename: str,
    storage_path: str,
    file_type: str,
    file_size: int,
    *,
    session_id: str | None = None,
    extracted_text: str | None = None,
) -> dict[str, Any]:
    """保存课件元数据。

    必须在 Storage 上传成功之后调用；如果这里失败，调用方应回滚删除
    Storage 对象，避免出现「对象存在但数据库无记录」的孤儿文件。
    """
    owner_id = require_text(owner_id, "owner_id", max_len=128)
    original_filename = require_text(original_filename, "original_filename", max_len=255)
    storage_path = require_text(storage_path, "storage_path", max_len=1024)
    file_type = _validate_file_type(file_type)

    try:
        size = int(file_size)
    except (TypeError, ValueError) as exc:
        raise ValidationError(f"file_size 必须是整数，收到 {file_size!r}") from exc
    if size <= 0:
        raise ValidationError("file_size 必须大于 0")
    if size > MAX_FILE_SIZE_BYTES:
        raise ValidationError(f"file_size 超过上限（{MAX_FILE_SIZE_BYTES} 字节）")

    payload: dict[str, Any] = {
        "owner_id": owner_id,
        "original_filename": original_filename,
        "storage_path": storage_path,
        "file_type": file_type,
        "file_size": size,
    }
    if session_id is not None:
        payload["session_id"] = require_uuid(session_id, "session_id")
    if extracted_text is not None:
        payload["extracted_text"] = require_text(
            extracted_text, "extracted_text", max_len=2_000_000
        )

    return insert_row(FILE_TABLE, payload, "保存文件元数据")


def get_file_metadata(file_id: str, owner_id: str | None = None) -> dict[str, Any] | None:
    """按文件 id 查询元数据。

    owner_id 强烈建议传入：service_role 绕过 RLS，不传就等于放弃了归属校验。
    """
    match: dict[str, Any] = {"id": require_uuid(file_id, "file_id")}
    if owner_id is not None:
        match["owner_id"] = require_text(owner_id, "owner_id", max_len=128)
    return fetch_one(FILE_TABLE, match, "查询文件元数据")


def get_file_by_storage_path(
    storage_path: str,
    owner_id: str | None = None,
) -> dict[str, Any] | None:
    """按 Storage 对象路径反查元数据。"""
    match: dict[str, Any] = {
        "storage_path": require_text(storage_path, "storage_path", max_len=1024)
    }
    if owner_id is not None:
        match["owner_id"] = require_text(owner_id, "owner_id", max_len=128)
    return fetch_one(FILE_TABLE, match, "按路径查询文件元数据")


def list_files(
    owner_id: str,
    *,
    session_id: str | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    """列出某个 owner 的课件，最新在前。"""
    owner_id = require_text(owner_id, "owner_id", max_len=128)
    match: dict[str, Any] = {"owner_id": owner_id}
    if session_id is not None:
        match["session_id"] = require_uuid(session_id, "session_id")

    return fetch_rows(
        FILE_TABLE,
        match,
        "列出文件元数据",
        order_by="created_at",
        descending=True,
        limit=max(1, min(int(limit), 200)),
    )


def update_file_metadata(owner_id: str, file_id: str, **fields: Any) -> dict[str, Any]:
    """更新元数据（绑定 session、写入解析文本等）。"""
    owner_id = require_text(owner_id, "owner_id", max_len=128)
    file_id = require_uuid(file_id, "file_id")
    payload = whitelist_fields(fields, UPDATABLE_FIELDS, "更新文件元数据")

    if "file_type" in payload:
        payload["file_type"] = _validate_file_type(payload["file_type"])
    if "file_size" in payload:
        try:
            payload["file_size"] = int(payload["file_size"])
        except (TypeError, ValueError) as exc:
            raise ValidationError("file_size 必须是整数") from exc
        if payload["file_size"] <= 0 or payload["file_size"] > MAX_FILE_SIZE_BYTES:
            raise ValidationError("file_size 超出允许范围")
    if "session_id" in payload and payload["session_id"] is not None:
        payload["session_id"] = require_uuid(payload["session_id"], "session_id")
    if "extracted_text" in payload and payload["extracted_text"] is not None:
        payload["extracted_text"] = require_text(
            payload["extracted_text"], "extracted_text", max_len=2_000_000
        )

    rows = update_rows(
        FILE_TABLE,
        payload,
        {"id": file_id, "owner_id": owner_id},
        "更新文件元数据",
    )
    if not rows:
        raise NotFoundError(f"文件元数据不存在或不属于该 owner：{file_id}")
    return rows[0]


def save_extracted_text(owner_id: str, file_id: str, text: str) -> dict[str, Any]:
    """单独写入解析文本（第三阶段复用，避免重复解析 PDF）。"""
    return update_file_metadata(owner_id, file_id, extracted_text=text)


def delete_file_metadata(owner_id: str, file_id: str) -> bool:
    """物理删除元数据。

    只应在 Storage 对象已删除之后调用，或用于清理上传失败的残留记录。
    """
    owner_id = require_text(owner_id, "owner_id", max_len=128)
    file_id = require_uuid(file_id, "file_id")
    return delete_rows(
        FILE_TABLE,
        {"id": file_id, "owner_id": owner_id},
        "删除文件元数据",
    ) > 0


__all__ = [
    "MAX_FILE_SIZE_BYTES",
    "create_file_record",
    "get_file_metadata",
    "get_file_by_storage_path",
    "list_files",
    "update_file_metadata",
    "save_extracted_text",
    "delete_file_metadata",
]
