"""课件上传/删除的服务层。

顺序很重要（与第一阶段的存储约定一致）：
  上传：Storage 先写 → 再写 uploaded_files 元数据 → 最后抽取文本回写。
  删除：先删 Storage 对象 → 再删元数据。
任一步失败都要尽量回滚，避免"对象存在但库里没记录"的孤儿文件。
"""

from __future__ import annotations

import logging
from typing import Any

from auth.guards import require_file, require_session
from auth.models import OwnerContext
from database import file_repository
from database.supabase_client import ValidationError
from services.text_extraction import extract_text
from storage.file_storage import get_storage

logger = logging.getLogger(__name__)


def upload_courseware(
    ctx: OwnerContext,
    session_id: str,
    filename: str,
    data: bytes,
    *,
    extract: bool = True,
) -> dict[str, Any]:
    """上传课件并落库，返回文件元数据（含 extracted_text 是否已写入）。"""
    require_session(session_id, ctx)
    storage = get_storage()

    # 1) 校验 + 上传（失败会抛 ValidationError / StorageError）
    upload = storage.upload_file(
        owner_id=ctx.owner_id,
        session_id=session_id,
        filename=filename,
        data=data,
    )

    record = None
    try:
        # 2) 元数据
        record = file_repository.create_file_record(
            ctx.owner_id,
            upload["original_filename"],
            upload["storage_path"],
            upload["file_type"],
            upload["file_size"],
            session_id=session_id,
        )

        # 3) 解析文本（失败不阻断上传，大纲阶段会再试）
        if extract:
            try:
                text = extract_text(upload["original_filename"], data)
                if text.strip():
                    record = file_repository.save_extracted_text(
                        ctx.owner_id, record["id"], text
                    )
                    logger.info("课件解析完成：%s（%d 字符）", record["id"], len(text))
            except Exception as exc:  # noqa: BLE001
                logger.warning("课件文本解析失败（可稍后重试）：%s", exc)

        return record
    except Exception:
        # 元数据写入失败 → 回滚 Storage 对象
        try:
            storage.delete_file(upload["storage_path"])
        except Exception as exc:  # noqa: BLE001
            logger.error("回滚 Storage 对象失败：%s", exc)
        raise


def list_courseware(
    ctx: OwnerContext,
    *,
    session_id: str | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """列出课件（可按会话过滤）。"""
    if session_id:
        require_session(session_id, ctx)
    return file_repository.list_files(ctx.owner_id, session_id=session_id, limit=limit)


def get_courseware(ctx: OwnerContext, file_id: str) -> dict[str, Any]:
    return require_file(file_id, ctx)


def delete_courseware(ctx: OwnerContext, file_id: str) -> bool:
    """删除课件：先删 Storage，再删元数据。"""
    row = require_file(file_id, ctx)
    storage = get_storage()

    removed_object = False
    try:
        removed_object = storage.delete_file(row["storage_path"])
    except Exception as exc:  # noqa: BLE001
        logger.warning("删除 Storage 对象失败（继续删元数据）：%s", exc)

    deleted = file_repository.delete_file_metadata(ctx.owner_id, file_id)
    logger.info(
        "删除课件 %s：对象=%s 元数据=%s", file_id, removed_object, deleted
    )
    return deleted


def reextract_text(ctx: OwnerContext, file_id: str) -> str:
    """重新解析课件文本（用于首次解析失败的情况）。"""
    row = require_file(file_id, ctx)
    storage = get_storage()
    data = storage.download_file(row["storage_path"])
    text = extract_text(row["original_filename"], data)
    if not text.strip():
        raise ValidationError("课件没有可提取的文本（可能是扫描版 PDF）")
    file_repository.save_extracted_text(ctx.owner_id, file_id, text)
    return text


__all__ = [
    "delete_courseware",
    "get_courseware",
    "list_courseware",
    "reextract_text",
    "upload_courseware",
]
