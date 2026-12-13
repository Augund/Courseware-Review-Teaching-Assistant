"""课件上传/删除的服务层。

顺序（方案 B：先预留 → 上传 → 写元数据）：
  1. 校验文件大小/类型（单文件 ≤ 50 MB）；
  2. 在数据库里原子**预留** 1 GB 项目额度中的这份字节数（并发安全）；
  3. 上传对象到 study-materials；
  4. 写 uploaded_files 元数据；
  5. 提交预留、失效用量缓存。
任何一步失败：删除已上传对象、释放预留、不留下任何数据库记录。

删除：
  * 先删 Storage 对象，并用 exists() 确认真的不在了；
  * Storage 删除失败 → **不删元数据**并抛错，避免“对象还在、记录却没了”的孤儿文件；
  * 删除成功后再删元数据，并立即使空间统计失效。
"""

from __future__ import annotations

import logging
from typing import Any

from auth.guards import require_file, require_session
from auth.models import OwnerContext
from database import file_repository
from database.supabase_client import ValidationError
from services import storage_quota_service
from services.text_extraction import extract_text
from storage.file_storage import (
    StorageError,
    StorageQuotaExceededError,
    get_storage,
    invalidate_usage_cache,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# 上传
# ---------------------------------------------------------------------------
def upload_courseware(
    ctx: OwnerContext,
    session_id: str,
    filename: str,
    data: bytes,
    *,
    extract: bool = True,
) -> dict[str, Any]:
    """上传课件并落库，返回文件元数据（含 extracted_text 是否已写入）。

    容量不足时抛 `StorageQuotaExceededError`（带可读的中文原因），
    此时既没有对象也没有数据库记录。
    """
    require_session(session_id, ctx)
    storage = get_storage()

    # 1) 校验（类型 / 幻数 / 单文件 50 MB 上限）
    info = storage.validate_file(filename, data)
    size_bytes = int(info["file_size"])

    # 2) 预选对象路径，然后原子预留（失败即拒绝，不触碰 Storage）
    proposed_path = storage.build_storage_path(
        ctx.owner_id, session_id, info["original_filename"]
    )
    storage_path = storage.ensure_unique_path(proposed_path)

    reservation = storage_quota_service.reserve(
        size_bytes, owner_id=ctx.owner_id, storage_path=storage_path
    )
    if reservation is None:
        usage = _safe_usage()
        detail = (
            f"文件 {storage_quota_service.format_bytes(size_bytes)}，"
            f"当前可用 {storage_quota_service.format_bytes(usage.available_bytes)}"
            if usage is not None
            else f"文件 {storage_quota_service.format_bytes(size_bytes)}"
        )
        raise StorageQuotaExceededError(
            f"项目存储空间不足（{detail}）。"
            "请先删除已有课件（侧边栏「已上传课件」里可以删除）后重试。"
        )

    uploaded = False
    try:
        # 3) 上传到固定路径（已保证唯一，不再让 upload_file 另起后缀）
        storage.upload_to_path(
            storage_path, data, content_type=info["content_type"]
        )
        uploaded = True

        # 4) 元数据（只有这一步成功，文件才算“存在”）
        record = file_repository.create_file_record(
            ctx.owner_id,
            info["original_filename"],
            storage_path,
            info["file_type"],
            size_bytes,
            session_id=session_id,
        )

        # 5) 落地：提交预留
        storage_quota_service.commit(reservation, record["id"])
        invalidate_usage_cache()

    except Exception:
        _compensate(storage, storage_path if uploaded else None)
        storage_quota_service.release(reservation)
        raise

    record = _extract_inline(ctx, record, info["original_filename"], data, extract=extract)
    return record


def _extract_inline(
    ctx: OwnerContext,
    record: dict[str, Any],
    filename: str,
    data: bytes,
    *,
    extract: bool,
) -> dict[str, Any]:
    """解析文本并回写（失败不阻断上传，大纲阶段会再试）。"""
    if not extract:
        return record
    try:
        text = extract_text(filename, data)
        if text.strip():
            record = file_repository.save_extracted_text(ctx.owner_id, record["id"], text)
            logger.info("课件解析完成：%s（%d 字符）", record["id"], len(text))
    except Exception as exc:  # noqa: BLE001
        logger.warning("课件文本解析失败（可稍后重试）：%s", exc)
    return record


def _compensate(storage: Any, storage_path: str | None) -> None:
    """回滚：删除刚上传的对象（若有）。"""
    if not storage_path:
        return
    try:
        storage.delete_file(storage_path)
        logger.info("已回滚删除 Storage 对象：%s", storage_path)
    except Exception as exc:  # noqa: BLE001
        logger.error("回滚 Storage 对象失败（需人工清理）：%s %s", storage_path, exc)


def _safe_usage():
    try:
        return storage_quota_service.current_usage(use_cache=False)
    except Exception:  # noqa: BLE001
        return None


# ---------------------------------------------------------------------------
# 查询
# ---------------------------------------------------------------------------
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


def count_courseware(ctx: OwnerContext) -> int:
    """当前 Owner 的课件数量（用于空间面板）。"""
    return len(file_repository.list_files(ctx.owner_id, limit=200))


def get_courseware(ctx: OwnerContext, file_id: str) -> dict[str, Any]:
    return require_file(file_id, ctx)


def download_courseware(ctx: OwnerContext, file_id: str) -> bytes:
    """按数据库记录的 storage_path 下载；归属先校验。"""
    row = require_file(file_id, ctx)
    return get_storage().download_file(row["storage_path"])


# ---------------------------------------------------------------------------
# 删除
# ---------------------------------------------------------------------------
def delete_courseware(ctx: OwnerContext, file_id: str) -> bool:
    """删除课件：先删 Storage 对象（并确认），再删元数据。

    Storage 删除失败时抛 `StorageError`，**保留**元数据以便重试，
    这样空间统计与记录始终一致。
    """
    row = require_file(file_id, ctx)
    storage = get_storage()
    storage_path = row["storage_path"]

    removed = storage.delete_file(storage_path)
    if storage.file_exists(storage_path):
        raise StorageError(
            "删除 Storage 对象失败：文件仍存在于存储中，"
            "已保留数据库记录以便重试。请稍后再试。"
        )

    deleted = file_repository.delete_file_metadata(ctx.owner_id, file_id)
    invalidate_usage_cache()
    logger.info("删除课件 %s：对象已删除=%s 元数据已删除=%s", file_id, removed, deleted)
    return deleted


# ---------------------------------------------------------------------------
# 重新解析
# ---------------------------------------------------------------------------
def reextract_text(ctx: OwnerContext, file_id: str) -> str:
    """重新解析课件文本（用于首次解析失败的情况）。"""
    row = require_file(file_id, ctx)
    data = get_storage().download_file(row["storage_path"])
    text = extract_text(row["original_filename"], data)
    if not text.strip():
        raise ValidationError("课件没有可提取的文本（可能是扫描版 PDF）")
    file_repository.save_extracted_text(ctx.owner_id, file_id, text)
    return text


# ---------------------------------------------------------------------------
# 空间
# ---------------------------------------------------------------------------
def storage_summary(ctx: OwnerContext) -> dict[str, Any]:
    """空间面板数据；统计失败时抛出可读错误，由 UI 降级展示。"""
    try:
        count = count_courseware(ctx)
    except Exception as exc:  # noqa: BLE001
        logger.warning("统计课件数量失败：%s", exc)
        count = None
    return storage_quota_service.storage_summary(courseware_count=count)


def check_upload_size(size_bytes: int) -> str | None:
    """上传前检查，返回提示文案（None 表示可以上传）。"""
    return storage_quota_service.preflight_message(size_bytes)


__all__ = [
    "check_upload_size",
    "count_courseware",
    "delete_courseware",
    "download_courseware",
    "get_courseware",
    "list_courseware",
    "reextract_text",
    "storage_summary",
    "upload_courseware",
]
