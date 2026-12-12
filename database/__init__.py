"""database 包：所有 PostgreSQL 访问都从这里出去。

约定：
  * 只有本包内的模块允许出现表名与 SQL 片段。
  * 每个数据访问函数的第一个参数必须是 owner_id（owner 隔离的根）。
  * 任何函数都必须处理异常并抛出统一的 RepositoryError 子类。
"""

from database.supabase_client import (  # noqa: F401
    ConflictError,
    NotFoundError,
    RepositoryError,
    ValidationError,
    get_supabase_client,
    reset_client,
)

__all__ = [
    "RepositoryError",
    "NotFoundError",
    "ConflictError",
    "ValidationError",
    "get_supabase_client",
    "reset_client",
]
