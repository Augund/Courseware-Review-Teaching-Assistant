"""项目存储容量管理（单 Bucket：study-materials）。

规则（与需求一致）：
  * 项目所有课件总大小 ≤ 1 GB（`STORAGE_TOTAL_MB`，默认 1024）；
  * 单个上传文件 ≤ 50 MB（`MAX_UPLOAD_MB`，与桶 file_size_limit 一致）；
  * 剩余空间 = 总容量 − Storage 中**真实已用字节**。

已用空间的来源（方案 A）：
  `database.storage_repository.get_bucket_usage()` → SQL 函数
  `storage_usage_total()` 直接在 `storage.objects` 上求和，
  因此不会因为本地记录缺失/残留而算错。

并发控制：
  真正写入前先调用 `reserve_slot()` 在数据库里占用这份字节数，
  两个设备同时上传时只有一个能通过「已用 + 未落地预留 + 本次 ≤ 1 GB」的检查。
  上传失败/放弃时释放预留；预留过期后由下一次预留自动回收。

重要：1 GB 是**应用级限制**，不是 Supabase 官方配额。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from config.settings import get_settings
from database import storage_repository
from storage.file_storage import get_usage_cache, get_storage, invalidate_usage_cache

logger = logging.getLogger(__name__)

MB = 1024 * 1024


class QuotaExceededError(RuntimeError):
    """项目容量不足，拒绝上传。"""


class FileTooLargeError(RuntimeError):
    """单个文件超过 50 MB 上限。"""


# ---------------------------------------------------------------------------
# 数据模型
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Usage:
    """某一刻的空间快照（字节）。"""

    total_bytes: int
    used_bytes: int
    reserved_bytes: int = 0
    object_count: int = 0

    @property
    def remaining_bytes(self) -> int:
        """至少 0；真实剩余还要扣掉未落地预留。"""
        return max(0, self.total_bytes - self.used_bytes)

    @property
    def available_bytes(self) -> int:
        """扣除未落地预留后真正还能用的字节数。"""
        return max(0, self.total_bytes - self.used_bytes - self.reserved_bytes)

    def as_dict(self) -> dict[str, int]:
        return {
            "total_bytes": self.total_bytes,
            "used_bytes": self.used_bytes,
            "reserved_bytes": self.reserved_bytes,
            "remaining_bytes": self.remaining_bytes,
            "available_bytes": self.available_bytes,
            "object_count": self.object_count,
        }


@dataclass(frozen=True)
class QuotaDecision:
    """上传前容量检查的结果。"""

    size_bytes: int
    allowed: bool
    reason: str | None = None
    usage: Usage | None = None


@dataclass(frozen=True)
class Reservation:
    """已占用的容量额度。"""

    reservation_id: str
    storage_path: str
    size_bytes: int
    bucket: str
    expires_at: Any = None

    @property
    def id(self) -> str:
        return self.reservation_id


# ---------------------------------------------------------------------------
# 格式化与纯计算（可离线测试）
# ---------------------------------------------------------------------------
def format_bytes(size: int | float | None) -> str:
    """人类可读的大小：0 B / 512 B / 1.5 KB / 350 MB / 1 GB。"""
    try:
        value = float(size or 0)
    except (TypeError, ValueError):
        value = 0.0
    if value <= 0:
        return "0 B"
    if value < 1024:
        return f"{int(value)} B"
    if value < MB:
        return _trim(f"{value / 1024:.1f}", "KB")
    if value < 1024 * MB:
        return _trim(f"{value / MB:.1f}", "MB")
    return _trim(f"{value / (1024 * MB):.2f}", "GB")


def _trim(number: str, unit: str) -> str:
    """去掉多余的 .0 / .00，让 1024 MB 显示成 1 GB、674 MB 不带小数。"""
    text = number.rstrip("0").rstrip(".") if "." in number else number
    return f"{text} {unit}"


def evaluate(
    usage: Usage,
    size_bytes: int,
    *,
    max_file_bytes: int | None = None,
) -> QuotaDecision:
    """纯计算：单个文件能否放进剩余空间。

    判定顺序：大小非正 → 超过单文件上限 → 超过可分配空间。
    """
    if size_bytes <= 0:
        return QuotaDecision(size_bytes, False, "文件内容为空，无法上传", usage)

    limit = max_file_bytes if max_file_bytes is not None else get_settings().max_upload_bytes
    if size_bytes > limit:
        return QuotaDecision(
            size_bytes,
            False,
            f"文件过大：{format_bytes(size_bytes)}，单个文件上限 {format_bytes(limit)}",
            usage,
        )

    if size_bytes > usage.available_bytes:
        if usage.reserved_bytes > 0:
            hint = (
                f"空间不足：文件 {format_bytes(size_bytes)}，"
                f"当前可用 {format_bytes(usage.available_bytes)}"
                f"（其中 {format_bytes(usage.reserved_bytes)} 正在被其它上传占用）。"
            )
        else:
            hint = (
                f"空间不足：文件 {format_bytes(size_bytes)}，"
                f"当前可用 {format_bytes(usage.available_bytes)}。"
            )
        return QuotaDecision(
            size_bytes,
            False,
            hint + "请先删除已有课件（侧边栏「已上传课件」里可以删除）后重试。",
            usage,
        )

    return QuotaDecision(size_bytes, True, None, usage)


# ---------------------------------------------------------------------------
# 用量查询
# ---------------------------------------------------------------------------
def current_usage(*, use_cache: bool = True) -> Usage:
    """读取当前空间快照。

    * 已用字节 / 对象数：Storage 真实统计（带 60 秒缓存）；
    * 未落地预留：预留表里仍在有效期内的字节数（不缓存，保证并发准确）。
    """
    settings = get_settings()
    cache = get_usage_cache()
    cache_key = f"usage:{settings.bucket}"

    usage_row: dict[str, int] | None = None
    if use_cache:
        cached = cache.get(cache_key)
        if isinstance(cached, dict):
            usage_row = cached

    if usage_row is None:
        usage_row = storage_repository.get_bucket_usage(settings.bucket)
        cache.set(cache_key, usage_row)

    reserved = _count_reserved_bytes()

    return Usage(
        total_bytes=settings.storage_total_bytes,
        used_bytes=int(usage_row.get("total_bytes") or 0),
        reserved_bytes=reserved,
        object_count=int(usage_row.get("object_count") or 0),
    )


def _count_reserved_bytes() -> int:
    """未落地的有效预留字节数（全局，不区分 Owner）。

    这是**全局 1 GB 额度**的一部分，所以必须跨 Owner 统计；
    具体查询由 repository 的 `sum_active_reservations()` 完成。
    """
    try:
        return int(storage_repository.sum_active_reservations())
    except Exception:  # noqa: BLE001 - 读不到预留表时退回 0，不影响已有检查
        logger.debug("读取预留表失败，按 0 计算未落地预留", exc_info=True)
        return 0


def check_upload(size_bytes: int) -> QuotaDecision:
    """上传前的检查（只读，不预留）。UI 用来提前提示。"""
    settings = get_settings()
    try:
        usage = current_usage()
    except Exception as exc:  # noqa: BLE001
        logger.warning("读取空间用量失败：%s", exc)
        return QuotaDecision(size_bytes, False, f"无法读取存储空间状态：{exc}", None)
    return evaluate(usage, size_bytes, max_file_bytes=settings.max_upload_bytes)


def reserve(size_bytes: int, *, owner_id: str, storage_path: str) -> Reservation | None:
    """原子预留。返回 None 表示容量不足。"""
    settings = get_settings()
    row = storage_repository.reserve_slot(
        owner_id,
        settings.bucket,
        storage_path,
        size_bytes,
        settings.storage_total_bytes,
        ttl_seconds=settings.storage_reservation_ttl_seconds,
    )
    if row is None:
        return None
    reservation = Reservation(
        reservation_id=str(row["id"]),
        storage_path=storage_path,
        size_bytes=int(size_bytes),
        bucket=settings.bucket,
        expires_at=row.get("expires_at"),
    )
    logger.info(
        "已预留容量：%s %s（%s）", reservation.reservation_id, storage_path, format_bytes(size_bytes)
    )
    return reservation


def commit(reservation: Reservation | None, file_id: str | None = None) -> bool:
    """标记预留已成功落地。"""
    if reservation is None:
        return False
    ok = storage_repository.commit_reservation(reservation.reservation_id, file_id)
    invalidate_usage_cache()
    return ok


def release(reservation: Reservation | None) -> bool:
    """释放预留（失败/取消时调用，幂等）。"""
    if reservation is None:
        return False
    try:
        ok = storage_repository.release_reservation(reservation.reservation_id)
    except Exception as exc:  # noqa: BLE001 - 释放失败不应掩盖原始错误
        logger.error("释放容量预留失败（将等待过期自动回收）：%s", exc)
        return False
    finally:
        invalidate_usage_cache()
    return ok


# ---------------------------------------------------------------------------
# UI 展示
# ---------------------------------------------------------------------------
def storage_summary(*, courseware_count: int | None = None) -> dict[str, Any]:
    """侧边栏/课件管理区需要的全部数字。"""
    settings = get_settings()
    usage = current_usage()
    percent = (usage.used_bytes / usage.total_bytes * 100) if usage.total_bytes else 0.0

    return {
        **usage.as_dict(),
        "total_mb": settings.storage_total_mb,
        "max_upload_mb": settings.max_upload_mb,
        "percent": round(min(max(percent, 0.0), 100.0), 1),
        "courseware_count": courseware_count,
        "bucket": settings.bucket,
        "used_label": format_bytes(usage.used_bytes),
        "remaining_label": format_bytes(usage.available_bytes),
        "total_label": format_bytes(usage.total_bytes),
        "max_upload_label": format_bytes(settings.max_upload_bytes),
        "reserved_label": format_bytes(usage.reserved_bytes),
    }


def preflight_message(size_bytes: int) -> str | None:
    """上传前给用户的一句话提示；没问题时返回 None。"""
    decision = check_upload(size_bytes)
    return None if decision.allowed else decision.reason


__all__ = [
    "FileTooLargeError",
    "QuotaDecision",
    "QuotaExceededError",
    "Reservation",
    "Usage",
    "check_upload",
    "commit",
    "current_usage",
    "evaluate",
    "format_bytes",
    "preflight_message",
    "release",
    "reserve",
    "storage_summary",
]
