"""Supabase 客户端与通用数据访问原语。

本模块只做三件事：
  1. 持有全局唯一的 Supabase Client（避免每次请求新建连接）。
  2. 把所有 postgrest / storage3 异常翻译成统一的业务异常。
  3. 提供 insert / update / fetch / delete 的薄封装。

注意：本模块使用服务端 Secret Key（service_role），它拥有 BYPASSRLS，
也就是说数据库层的 RLS 拦不住它。因此「只返回当前 owner 的数据」这件事
必须由每个 repository 函数显式带 owner_id 过滤来实现。
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping, Sequence

from config.settings import get_settings

try:  # postgrest 是 supabase 的依赖，正常都在
    from postgrest.exceptions import APIError
except Exception:  # pragma: no cover
    class APIError(Exception):  # type: ignore[no-redef]
        code = None
        message = ""
        details = ""


logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# 异常体系
# ---------------------------------------------------------------------------
class RepositoryError(RuntimeError):
    """数据访问失败的基类。"""


class NotFoundError(RepositoryError):
    """期望的记录不存在，或不属于当前 owner。"""


class ConflictError(RepositoryError):
    """唯一约束冲突等。"""


class ValidationError(RepositoryError):
    """入参不合法（在发请求前就拦下）。"""


# ---------------------------------------------------------------------------
# 客户端
# ---------------------------------------------------------------------------
_client = None


def get_supabase_client():
    """返回进程内共享的 Supabase 客户端（惰性创建）。"""
    global _client
    if _client is None:
        settings = get_settings()
        settings.assert_ready()
        from supabase import create_client  # 延迟导入，便于给出友好报错

        _client = create_client(settings.supabase_url, settings.supabase_key)
        logger.info(
            "Supabase 客户端已创建：url=%s bucket=%s key_role=%s",
            settings.supabase_url,
            settings.bucket,
            settings.key_role,
        )
    return _client


def reset_client() -> None:
    """丢弃单例（测试或切换项目时使用）。"""
    global _client
    _client = None


# ---------------------------------------------------------------------------
# 异常翻译
# ---------------------------------------------------------------------------
def _translate(exc: Exception, context: str) -> RepositoryError:
    code = str(getattr(exc, "code", "") or "")
    message = str(getattr(exc, "message", "") or exc)
    details = str(getattr(exc, "details", "") or "")
    combined = f"{message} {details}".lower()

    if code == "23505" or "duplicate key" in combined:
        return ConflictError(f"{context} 失败：记录已存在（唯一约束冲突）。{message}")
    if code == "23503" or "violates foreign key" in combined:
        return RepositoryError(f"{context} 失败：外键约束不满足（owner/session/file 不存在）。{message}")
    if code == "23514" or "violates check constraint" in combined:
        return ValidationError(f"{context} 失败：字段取值不合法。{message}")
    if code == "42P01" or ("does not exist" in combined and "relation" in combined):
        return RepositoryError(
            f"{context} 失败：表不存在。请先在 Supabase SQL Editor 执行 database/schema.sql。{message}"
        )
    if code == "42501" or "row-level security" in combined or "permission denied" in combined:
        return RepositoryError(
            f"{context} 失败：权限不足。当前密钥可能不是 service_role，"
            f"或 anon 权限已被回收。请检查 SUPABASE_KEY。{message}"
        )
    return RepositoryError(f"{context} 失败：{message}")


def _execute(builder: Any, context: str) -> list[dict[str, Any]]:
    """执行一个 postgrest builder，统一处理异常并归一化返回值。"""
    try:
        response = builder.execute()
    except APIError as exc:
        raise _translate(exc, context) from exc
    except Exception as exc:  # 网络错误、JSON 解析错误等
        raise RepositoryError(f"{context} 失败：{exc}") from exc

    data = getattr(response, "data", None)
    if data is None:
        return []
    if isinstance(data, dict):
        return [data]
    return list(data)


# ---------------------------------------------------------------------------
# 入参校验
# ---------------------------------------------------------------------------
def require_text(value: Any, field_name: str, *, min_len: int = 1, max_len: int = 100_000) -> str:
    if not isinstance(value, str):
        raise ValidationError(f"{field_name} 必须是字符串，收到 {type(value).__name__}")
    text = value.strip()
    if len(text) < min_len:
        raise ValidationError(f"{field_name} 不能为空")
    if len(text) > max_len:
        raise ValidationError(f"{field_name} 超长（{len(text)} > {max_len}）")
    return text


def require_uuid(value: Any, field_name: str) -> str:
    if value is None:
        raise ValidationError(f"{field_name} 不能为空")
    try:
        return str(uuid.UUID(str(value)))
    except (ValueError, AttributeError, TypeError) as exc:
        raise ValidationError(f"{field_name} 不是合法 UUID：{value!r}") from exc


def utc_now_iso() -> str:
    """当前 UTC 时间的 ISO 8601 字符串。

    为什么不用 "now()"：PostgREST 的请求体是 JSON 值，不会执行 SQL 函数，
    直接把字符串 "now()" 写进 timestamptz 列会报类型错误。
    """
    return datetime.now(timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# 通用 CRUD 原语
# ---------------------------------------------------------------------------
def get_table(name: str):
    """取一个表 builder。表名只允许来自本包的常量。"""
    return get_supabase_client().table(name)


def fetch_rows(
    table: str,
    match: Mapping[str, Any],
    context: str,
    *,
    columns: str = "*",
    order_by: str | None = None,
    descending: bool = False,
    limit: int | None = None,
    offset: int | None = None,
    neq: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    builder = get_table(table).select(columns)
    for key, value in match.items():
        builder = builder.eq(key, value)
    for key, value in (neq or {}).items():
        builder = builder.neq(key, value)
    if order_by:
        builder = builder.order(order_by, desc=descending)
    if limit is not None:
        builder = builder.limit(int(limit))
    if offset:
        builder = builder.offset(int(offset))
    return _execute(builder, context)


def fetch_one(
    table: str,
    match: Mapping[str, Any],
    context: str,
    *,
    columns: str = "*",
) -> dict[str, Any] | None:
    rows = fetch_rows(table, match, context, columns=columns, limit=1)
    return rows[0] if rows else None


def insert_row(
    table: str,
    payload: Mapping[str, Any],
    context: str,
    *,
    id_field: str = "id",
) -> dict[str, Any]:
    """插入一行并回读。

    主键在客户端生成，这样即使 postgrest 配置成不返回 representation，
    也能稳定地按 id 回读刚写入的行。
    """
    data = dict(payload)
    data.setdefault(id_field, str(uuid.uuid4()))
    _execute(get_table(table).insert(data), context)

    row = fetch_one(table, {id_field: data[id_field]}, f"{context}（回读）")
    if row is None:
        raise RepositoryError(f"{context} 失败：写入后回读不到记录 id={data[id_field]}")
    return row


def update_rows(
    table: str,
    payload: Mapping[str, Any],
    match: Mapping[str, Any],
    context: str,
) -> list[dict[str, Any]]:
    if not match:
        raise ValidationError(f"{context} 拒绝执行：必须提供至少一个过滤条件")
    if not payload:
        raise ValidationError(f"{context} 拒绝执行：没有要更新的字段")

    builder = get_table(table).update(dict(payload))
    for key, value in match.items():
        builder = builder.eq(key, value)
    _execute(builder, context)
    return fetch_rows(table, match, f"{context}（回读）")


def delete_rows(table: str, match: Mapping[str, Any], context: str) -> int:
    """删除匹配行，返回实际影响行数。

    先读后删：既能让返回值可靠（postgrest 在某些配置下不返回被删行），
    也顺带保证过滤条件真的命中了当前 owner 的数据。
    """
    if not match:
        raise ValidationError(f"{context} 拒绝执行：禁止无过滤条件删除")

    existing = fetch_rows(table, match, f"{context}（删除前核对）")
    if not existing:
        return 0

    builder = get_table(table).delete()
    for key, value in match.items():
        builder = builder.eq(key, value)
    _execute(builder, context)

    remaining = fetch_rows(table, match, f"{context}（删除后核对）")
    return len(existing) - len(remaining)


def whitelist_fields(
    payload: Mapping[str, Any],
    allowed: Iterable[str],
    context: str,
) -> dict[str, Any]:
    """只保留允许更新的字段，防止调用方误传 owner_id / id 改坏数据。"""
    allowed_set = set(allowed)
    unknown = set(payload) - allowed_set
    if unknown:
        raise ValidationError(
            f"{context} 收到不可更新的字段：{', '.join(sorted(unknown))}；"
            f"允许的字段：{', '.join(sorted(allowed_set))}"
        )
    return dict(payload)


def ensure_sequence_non_empty(values: Sequence[Any], field_name: str) -> None:
    if not values:
        raise ValidationError(f"{field_name} 不能为空")
