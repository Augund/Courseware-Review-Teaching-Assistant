"""Supabase Storage 私有桶操作。

桶：study-materials（private，全项目唯一桶）
路径规范：{owner_id}/{session_id}/{filename}
未绑定 session 时使用占位目录 `_unassigned`，后续可通过 move 迁移。

关键约束：
  * 桶必须是私有的，不生成公开 URL；需要临时下载时用带过期时间的签名 URL。
  * Streamlit Community Cloud 的本地磁盘不可靠，所以文件只存在于 Storage。
  * 上传顺序（方案 B）：先预留容量 → 上传对象 → 写 uploaded_files 元数据；
    失败时删除对象、释放预留（见 services/file_service.py）。
  * 项目总容量 1 GB 是**应用级限制**；本模块只提供「真实对象大小」的读取手段，
    真正的配额判定与记账在 database/storage_repository.py。
"""

from __future__ import annotations

import logging
import re
import threading
import time
import uuid
from typing import Any, Iterable

from config.settings import ALLOWED_EXTENSIONS, get_settings
from database.supabase_client import RepositoryError, ValidationError, get_supabase_client

logger = logging.getLogger(__name__)

UNASSIGNED_DIR = "_unassigned"
MAX_FILENAME_LEN = 120
_SUSPICIOUS_CHARS = re.compile(r'[\x00-\x1f\x7f/\\<>:"|?*\r\n\t]')

#: 递归列目录时每层的分页大小（Supabase 对 limit 有上限，100 最稳）
LIST_PAGE_SIZE = 100
#: 单层最多翻多少页，避免异常目录导致死循环
LIST_MAX_PAGES = 200
#: 递归最大深度（owner/session/file 只有 2 层目录，留余量）
LIST_MAX_DEPTH = 5


class StorageError(RepositoryError):
    """Storage 操作失败。"""


class StorageNotFoundError(StorageError):
    """对象不存在。"""


class StorageQuotaExceededError(StorageError):
    """项目容量不足（服务层在调用 Storage 之前就会抛出）。"""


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

    def upload_to_path(
        self,
        storage_path: str,
        data: bytes,
        *,
        content_type: str | None = None,
        overwrite: bool = False,
    ) -> str:
        """上传到**指定路径**（调用方已保证路径唯一/已预留）。

        返回实际写入的对象路径。
        """
        if not storage_path:
            raise ValidationError("storage_path 不能为空")
        self._call(
            "上传文件",
            self._bucket.upload,
            storage_path,
            bytes(data),
            {
                "content-type": content_type or "application/octet-stream",
                "upsert": "true" if overwrite else "false",
            },
        )
        logger.info("已上传 %s（%d 字节）", storage_path, len(data))
        return storage_path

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
        invalidate_usage_cache()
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

    def ensure_unique_path(self, storage_path: str) -> str:
        """公开版 _uniquify_path：上传前确定最终对象路径（供容量预留使用）。"""
        return storage_path if not self.file_exists(storage_path) else self._uniquify_path(storage_path)

    # -- 用量统计（真实对象大小）-------------------------------------------
    def get_object_size(self, storage_path: str) -> int | None:
        """读取单个对象的字节数；对象不存在返回 None。

        `bucket.info()` 返回 `size` 字段（已实测），比 list 扫描更可靠。
        """
        storage_path = (storage_path or "").strip()
        if not storage_path:
            raise ValidationError("storage_path 不能为空")

        bucket = self._bucket
        info_fn = getattr(bucket, "info", None)
        if callable(info_fn):
            try:
                info = info_fn(storage_path) or {}
            except Exception as exc:  # noqa: BLE001
                if _is_not_found(exc):
                    return None
                raise _translate(exc, f"读取对象大小 {storage_path}") from exc
            size = _entry_size(info)
            return size if size is not None else 0

        meta = self.get_file_metadata(storage_path)
        return _entry_size(meta) if meta else None

    def list_objects_recursive(
        self,
        prefix: str = "",
        *,
        max_depth: int = LIST_MAX_DEPTH,
    ) -> list[dict[str, Any]]:
        """递归列出某前缀下的**全部对象**（含子目录），返回 [{path, size, ...}]。

        为什么需要递归：Storage 的 list 只返回一层，且单次最多约 100 条，
        因此必须按目录逐层展开并且分页，才能得到真实的总字节数。
        """
        objects: list[dict[str, Any]] = []
        self._walk(prefix or "", 0, max_depth, objects)
        return objects

    def _walk(
        self,
        prefix: str,
        depth: int,
        max_depth: int,
        out: list[dict[str, Any]],
    ) -> None:
        for entry in self._list_all(prefix):
            name = str(entry.get("name") or "")
            if not name:
                continue
            path = f"{prefix}/{name}" if prefix else name
            if _is_folder_entry(entry):
                if depth + 1 <= max_depth:
                    self._walk(path, depth + 1, max_depth, out)
                else:
                    logger.warning("目录层级超过上限，跳过：%s", path)
                continue
            size = _entry_size(entry)
            out.append(
                {
                    "path": path,
                    "size": int(size or 0),
                    "updated_at": _pick(entry, "updated_at", "updatedAt", "created_at"),
                }
            )

    def _list_all(self, prefix: str) -> Iterable[dict[str, Any]]:
        """按 offset 分页取完一个目录。"""
        offset = 0
        for _ in range(LIST_MAX_PAGES):
            page = self._call(
                f"列出对象 {prefix or '/'}",
                self._bucket.list,
                prefix,
                {
                    "limit": LIST_PAGE_SIZE,
                    "offset": offset,
                    "sortBy": {"column": "name", "order": "asc"},
                },
            )
            entries = [_as_dict(e) for e in page or []]
            if not entries:
                return
            yield from entries
            if len(entries) < LIST_PAGE_SIZE:
                return
            offset += LIST_PAGE_SIZE
        logger.warning("目录 %s 分页超过上限，可能未统计完全", prefix)

    def usage_recursive(self, prefix: str = "") -> dict[str, Any]:
        """返回 {object_count, total_bytes}（基于递归列举）。"""
        objects = self.list_objects_recursive(prefix)
        return {
            "object_count": len(objects),
            "total_bytes": sum(int(item.get("size") or 0) for item in objects),
        }


# ---------------------------------------------------------------------------
# 条目解析辅助（兼容 dict / 对象两种返回形态）
# ---------------------------------------------------------------------------
_NOT_FOUND_MARKERS = ("not found", "object not found", "404")


def _as_dict(entry: Any) -> dict[str, Any]:
    if isinstance(entry, dict):
        return entry
    data = getattr(entry, "__dict__", None)
    return dict(data) if isinstance(data, dict) else {}


def _pick(entry: dict[str, Any], *names: str) -> Any:
    for name in names:
        if entry.get(name) is not None:
            return entry.get(name)
    return None


def _is_folder_entry(entry: dict[str, Any]) -> bool:
    """目录条目没有 id；文件条目有 id。"""
    if entry.get("id"):
        return False
    metadata = entry.get("metadata") or {}
    return not metadata and entry.get("name") is not None


def _entry_size(entry: dict[str, Any]) -> int | None:
    metadata = entry.get("metadata") or {}
    for source in (entry.get("size"), metadata.get("size"), metadata.get("contentLength")):
        if source is None:
            continue
        try:
            return int(source)
        except (TypeError, ValueError):
            continue
    return None


def _is_not_found(exc: Exception) -> bool:
    status = getattr(exc, "statusCode", None) or getattr(exc, "status_code", None)
    if status == 404:
        return True
    message = str(getattr(exc, "message", "") or exc).lower()
    return any(marker in message for marker in _NOT_FOUND_MARKERS)


# ---------------------------------------------------------------------------
# 用量缓存（进程级，线程安全；上传/删除后由服务层主动失效）
# ---------------------------------------------------------------------------
class UsageCache:
    """极简 TTL + 键值缓存，避免每次 Streamlit rerun 都扫一遍桶。"""

    def __init__(self, ttl_seconds: int = 60) -> None:
        self.ttl_seconds = max(0, int(ttl_seconds))
        self._data: dict[str, tuple[float, Any]] = {}
        self._lock = threading.Lock()

    def get(self, key: str) -> Any | None:
        if self.ttl_seconds <= 0:
            return None
        with self._lock:
            item = self._data.get(key)
        if item is None:
            return None
        stored_at, value = item
        if time.time() - stored_at > self.ttl_seconds:
            with self._lock:
                self._data.pop(key, None)
            return None
        return value

    def set(self, key: str, value: Any) -> None:
        if self.ttl_seconds <= 0:
            return
        with self._lock:
            self._data[key] = (time.time(), value)

    def invalidate(self, key: str | None = None) -> None:
        with self._lock:
            if key is None:
                self._data.clear()
            else:
                self._data.pop(key, None)


_usage_cache: UsageCache | None = None


def get_usage_cache() -> UsageCache:
    """返回进程内共享的用量缓存（TTL 来自 STORAGE_USAGE_CACHE_SECONDS）。"""
    global _usage_cache
    if _usage_cache is None:
        ttl = get_settings().storage_usage_cache_seconds
        _usage_cache = UsageCache(ttl_seconds=ttl)
    return _usage_cache


def invalidate_usage_cache() -> None:
    """上传/删除后调用，让下一次读取重新统计。"""
    get_usage_cache().invalidate()


_default_storage: FileStorage | None = None


def get_storage() -> FileStorage:
    """返回进程内共享的 FileStorage。"""
    global _default_storage
    if _default_storage is None:
        _default_storage = FileStorage()
    return _default_storage


__all__ = [
    "FileStorage",
    "LIST_MAX_DEPTH",
    "LIST_PAGE_SIZE",
    "StorageError",
    "StorageNotFoundError",
    "StorageQuotaExceededError",
    "UNASSIGNED_DIR",
    "UsageCache",
    "get_storage",
    "get_usage_cache",
    "invalidate_usage_cache",
    "sanitize_filename",
]
