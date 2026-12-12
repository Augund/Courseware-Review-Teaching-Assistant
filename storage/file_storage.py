"""Supabase Storage 私有桶操作。

桶：study-materials（private）
路径规范：{owner_id}/{session_id}/{filename}
未绑定 session 时使用占位目录 `_unassigned`，后续可通过 move 迁移。

关键约束：
  * 桶必须是私有的，不生成公开 URL；需要临时下载时用带过期时间的签名 URL。
  * Streamlit Community Cloud 的本地磁盘不可靠，所以文件只存在于 Storage。
  * 上传顺序：先 upload 到 Storage → 再写 uploaded_files 元数据；
    若元数据写入失败，调用方应回滚删除 Storage 对象（见 tests/test_storage.py）。
"""

from __future__ import annotations

import logging
import re
import uuid
from typing import Any

from config.settings import ALLOWED_EXTENSIONS, get_settings
from database.supabase_client import RepositoryError, ValidationError, get_supabase_client

logger = logging.getLogger(__name__)

UNASSIGNED_DIR = "_unassigned"
MAX_FILENAME_LEN = 120
_SUSPICIOUS_CHARS = re.compile(r'[\x00-\x1f\x7f/\\<>:"|?*\r\n\t]')


class StorageError(RepositoryError):
    """Storage 操作失败。"""


class StorageNotFoundError(StorageError):
    """对象不存在。"""


def _translate(exc: Exception, context: str) -> StorageError:
    message = str(getattr(exc, "message", "") or exc)
    status = getattr(exc, "statusCode", None) or getattr(exc, "status_code", None)
    lowered = message.lower()

    if status in (400, 404) or "not found" in lowered or "object not found" in lowered:
        return StorageNotFoundError(f"{context} 失败：对象不存在。{message}")
    if status == 403 or "permission" in lowered or "unauthorized" in lowered:
        return StorageError(
            f"{context} 失败：无权限。请确认使用 service_role 密钥且桶 study-materials 为私有。{message}"
        )
    if "duplicate" in lowered or "already exists" in lowered:
        return StorageError(f"{context} 失败：同名对象已存在且未开启覆盖。{message}")
    if "payload too large" in lowered or "exceeded the maximum allowed size" in lowered:
        return StorageError(f"{context} 失败：文件超过桶的大小上限。{message}")
    return StorageError(f"{context} 失败：{message}")


def sanitize_filename(filename: str) -> str:
    """清洗文件名：去目录、去控制字符与保留字符、限制长度。

    允许中文等 Unicode 字符（Supabase 对象 key 支持 UTF-8）。
    """
    if not filename or not str(filename).strip():
        raise ValidationError("文件名不能为空")

    name = str(filename).replace("\\", "/")
    name = name.rsplit("/", 1)[-1]  # 防止 ../../ 路径穿越
    name = _SUSPICIOUS_CHARS.sub("_", name).strip(" .")

    if not name:
        raise ValidationError("文件名清洗后为空")

    stem, dot, ext = name.rpartition(".")
    if not dot:
        raise ValidationError(f"文件名缺少扩展名：{filename!r}")
    stem = stem.strip(" ._") or "file"
    if len(stem) > MAX_FILENAME_LEN:
        stem = stem[:MAX_FILENAME_LEN]
    ext = ext.lower()

    return f"{stem}.{ext}"


def _extension_of(filename: str) -> str:
    _, dot, ext = filename.rpartition(".")
    if not dot or not ext:
        raise ValidationError(f"无法识别扩展名：{filename!r}")
    return ext.lower()


def _sniff_matches(ext: str, data: bytes) -> bool:
    """文件头校验，防止把 .exe 改名成 .pdf 混进来。"""
    if ext == "pdf":
        return data.startswith(b"%PDF-")
    if ext in {"docx", "pptx"}:
        # OOXML 本质是 zip
        return data.startswith(b"PK\x03\x04")
    if ext in {"txt", "md"}:
        # 纯文本没有魔数，退化为「不是二进制可执行/压缩包」
        return not (data.startswith(b"MZ") or data.startswith(b"\x7fELF"))
    return False


class FileStorage:
    """私有桶的文件操作封装。"""

    def __init__(
        self,
        *,
        bucket: str | None = None,
        max_upload_bytes: int | None = None,
        allowed_extensions: dict[str, str] | None = None,
    ) -> None:
        settings = get_settings()
        settings.assert_ready()
        self.bucket = bucket or settings.bucket
        self.max_upload_bytes = max_upload_bytes or settings.max_upload_bytes
        self.allowed_extensions = allowed_extensions or dict(ALLOWED_EXTENSIONS)

    # -- 内部 --------------------------------------------------------------
    @property
    def _bucket(self):
        return get_supabase_client().storage.from_(self.bucket)

    def _call(self, context: str, fn, *args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except Exception as exc:
            raise _translate(exc, context) from exc

    # -- 校验 --------------------------------------------------------------
    def validate_file(self, filename: str, data: bytes) -> dict[str, Any]:
        """校验类型与大小，返回规范化信息；不合法直接抛 ValidationError。"""
        if not isinstance(data, (bytes, bytearray)):
            raise ValidationError("文件内容必须是 bytes")
        if len(data) == 0:
            raise ValidationError("文件内容为空")
        if len(data) > self.max_upload_bytes:
            raise ValidationError(
                f"文件过大：{len(data)} 字节 > 上限 {self.max_upload_bytes} 字节"
            )

        safe_name = sanitize_filename(filename)
        ext = _extension_of(safe_name)
        if ext not in self.allowed_extensions:
            raise ValidationError(
                f"不支持的文件类型 .{ext}，允许：{sorted(self.allowed_extensions)}"
            )
        if not _sniff_matches(ext, bytes(data[:16])):
            raise ValidationError(
                f"文件内容与扩展名 .{ext} 不匹配（可能是伪造扩展名）"
            )

        return {
            "original_filename": safe_name,
            "file_type": ext,
            "file_size": len(data),
            "content_type": self.allowed_extensions[ext],
        }

    def build_storage_path(
        self,
        owner_id: str,
        session_id: str | None,
        filename: str,
    ) -> str:
        owner = (owner_id or "").strip()
        if not owner or "/" in owner or "\\" in owner:
            raise ValidationError(f"owner_id 不合法：{owner_id!r}")
        folder = (session_id or UNASSIGNED_DIR).strip()
        if "/" in folder or "\\" in folder:
            raise ValidationError(f"session_id 不合法：{session_id!r}")
        return f"{owner}/{folder}/{sanitize_filename(filename)}"

    # -- 基本操作 ----------------------------------------------------------
    def upload_file(
        self,
        *,
        owner_id: str,
        session_id: str | None,
        filename: str,
        data: bytes,
        content_type: str | None = None,
        overwrite: bool = False,
    ) -> dict[str, Any]:
        """上传文件，返回存储元信息（不含数据库记录）。"""
        info = self.validate_file(filename, data)
        storage_path = self.build_storage_path(owner_id, session_id, info["original_filename"])

        if not overwrite and self.file_exists(storage_path):
            storage_path = self._uniquify_path(storage_path)

        self._call(
            "上传文件",
            self._bucket.upload,
            storage_path,
            bytes(data),
            {
                "content-type": content_type or info["content_type"],
                "upsert": "true" if overwrite else "false",
            },
        )
        logger.info("已上传 %s（%d 字节）", storage_path, info["file_size"])

        return {
            "owner_id": owner_id,
            "session_id": session_id,
            "storage_path": storage_path,
            "bucket": self.bucket,
            **info,
        }

    def download_file(self, storage_path: str) -> bytes:
        """下载对象内容。"""
        response = self._call("下载文件", self._bucket.download, storage_path)
        if isinstance(response, (bytes, bytearray)):
            return bytes(response)
        # 某些版本返回 file-like 或带 .content 的响应
        content = getattr(response, "content", None)
        if content is not None:
            return bytes(content)
        raise StorageError(f"下载文件失败：无法识别的返回类型 {type(response).__name__}")

    def delete_file(self, storage_path: str) -> bool:
        """删除对象；对象本就不存在时返回 False，不抛异常（幂等）。"""
        if not self.file_exists(storage_path):
            return False
        response = self._call("删除文件", self._bucket.remove, [storage_path])
        removed = response if isinstance(response, list) else getattr(response, "data", None) or []
        logger.info("已删除 %s（返回 %d 条）", storage_path, len(removed) if removed else 0)
        return True

    def file_exists(self, storage_path: str) -> bool:
        return self.get_file_metadata(storage_path) is not None

    def get_file_metadata(self, storage_path: str) -> dict[str, Any] | None:
        """查询对象元数据（来自 storage.objects），不存在返回 None。"""
        storage_path = (storage_path or "").strip()
        if not storage_path:
            raise ValidationError("storage_path 不能为空")

        if "/" in storage_path:
            folder, name = storage_path.rsplit("/", 1)
        else:
            folder, name = "", storage_path

        try:
            entries = self._bucket.list(folder, {"search": name, "limit": 100})
        except Exception as exc:
            raise _translate(exc, f"查询对象元数据 {storage_path}") from exc

        for entry in entries or []:
            entry_name = entry.get("name") if isinstance(entry, dict) else getattr(entry, "name", None)
            if entry_name == name:
                meta = dict(entry) if isinstance(entry, dict) else {"name": entry_name}
                meta.setdefault("storage_path", storage_path)
                meta.setdefault("bucket", self.bucket)
                return meta
        return None

    def list_files(self, prefix: str = "", limit: int = 100) -> list[dict[str, Any]]:
        """列出某个前缀（目录）下的对象。"""
        entries = self._call(
            f"列出对象 {prefix}",
            self._bucket.list,
            prefix,
            {"limit": max(1, min(int(limit), 1000))},
        )
        return [dict(e) if isinstance(e, dict) else vars(e) for e in entries or []]

    def create_signed_url(self, storage_path: str, *, expires_in: int = 60) -> str:
        """生成短期签名 URL。私有桶唯一的对外下载方式。"""
        expires_in = max(10, min(int(expires_in), 24 * 3600))
        response = self._call(
            "生成签名 URL",
            self._bucket.create_signed_url,
            storage_path,
            expires_in,
        )
        if isinstance(response, dict):
            url = response.get("signedURL") or response.get("signed_url") or ""
        else:
            url = getattr(response, "signedURL", "") or ""
        if not url:
            raise StorageError("生成签名 URL 失败：返回为空")
        return url

    # -- 辅助 --------------------------------------------------------------
    def _uniquify_path(self, storage_path: str) -> str:
        """同名对象存在时追加短随机后缀，避免覆盖用户文件。"""
        folder, _, name = storage_path.rpartition("/")
        stem, dot, ext = name.rpartition(".")
        suffix = uuid.uuid4().hex[:8]
        candidate = f"{stem}_{suffix}.{ext}" if dot else f"{name}_{suffix}"
        return f"{folder}/{candidate}" if folder else candidate


_default_storage: FileStorage | None = None


def get_storage() -> FileStorage:
    """返回进程内共享的 FileStorage。"""
    global _default_storage
    if _default_storage is None:
        _default_storage = FileStorage()
    return _default_storage


__all__ = [
    "FileStorage",
    "StorageError",
    "StorageNotFoundError",
    "UNASSIGNED_DIR",
    "get_storage",
    "sanitize_filename",
]
