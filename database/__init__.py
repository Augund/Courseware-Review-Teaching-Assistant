"""database package: all PostgreSQL access goes out through here.

Conventions:
  * Table names and SQL fragments may appear only in modules inside this package.
  * The first parameter of every data-access function must be owner_id (the root of owner isolation).
  * Every function must handle exceptions and raise a unified RepositoryError subclass.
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
