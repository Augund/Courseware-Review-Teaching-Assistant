"""Supabase client and generic data-access primitives.

This module does only three things:
  1. Hold the single global Supabase Client (avoiding a new connection per request).
  2. Translate all postgrest / storage3 exceptions into unified business exceptions.
  3. Provide thin wrappers for insert / update / fetch / delete.

Note: this module uses the server-side Secret Key (service_role), which has BYPASSRLS,
so database-level RLS cannot stop it. Therefore "return only the current owner's data" must be
implemented by each repository function explicitly filtering on owner_id.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping, Sequence

from config.settings import get_settings

try:  # postgrest is a dependency of supabase and is normally present
    from postgrest.exceptions import APIError
except Exception:  # pragma: no cover
    class APIError(Exception):  # type: ignore[no-redef]
        code = None
        message = ""
        details = ""


logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Exception hierarchy
# ---------------------------------------------------------------------------
class RepositoryError(RuntimeError):
    """Base class for data-access failures."""


class NotFoundError(RepositoryError):
    """The expected record does not exist or does not belong to the current owner."""


class ConflictError(RepositoryError):
    """Unique constraint conflict, etc."""


class ValidationError(RepositoryError):
    """Invalid argument (rejected before sending the request)."""


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------
_client = None


def get_supabase_client():
    """Return the process-wide shared Supabase client (lazily created)."""
    global _client
    if _client is None:
        settings = get_settings()
        settings.assert_ready()
        from supabase import create_client  # Deferred import for friendlier errors

        _client = create_client(settings.supabase_url, settings.supabase_key)
        logger.info(
            "Supabase client created: url=%s bucket=%s key_role=%s",
            settings.supabase_url,
            settings.bucket,
            settings.key_role,
        )
    return _client


def reset_client() -> None:
    """Discard the singleton (used in tests or when switching projects)."""
    global _client
    _client = None


# ---------------------------------------------------------------------------
# Exception translation
# ---------------------------------------------------------------------------
def _translate(exc: Exception, context: str) -> RepositoryError:
    code = str(getattr(exc, "code", "") or "")
    message = str(getattr(exc, "message", "") or exc)
    details = str(getattr(exc, "details", "") or "")
    combined = f"{message} {details}".lower()

    if code == "23505" or "duplicate key" in combined:
        return ConflictError(f"{context} failed: the record already exists (unique constraint conflict). {message}")
    if code == "23503" or "violates foreign key" in combined:
        return RepositoryError(f"{context} failed: foreign key constraint not satisfied (owner/session/file does not exist). {message}")
    if code == "23514" or "violates check constraint" in combined:
        return ValidationError(f"{context} failed: invalid field value. {message}")
    if code == "42P01" or ("does not exist" in combined and "relation" in combined):
        return RepositoryError(
            f"{context} failed: the table does not exist. Please run database/schema.sql in the Supabase SQL Editor first. {message}"
        )
    if code == "42501" or "row-level security" in combined or "permission denied" in combined:
        return RepositoryError(
            f"{context} failed: insufficient permission. The current key may not be service_role, "
            f"or anon privileges have been revoked. Please check SUPABASE_KEY. {message}"
        )
    return RepositoryError(f"{context} failed: {message}")


def _execute(builder: Any, context: str) -> list[dict[str, Any]]:
    """Execute a postgrest builder, translating exceptions and normalizing the return value."""
    try:
        response = builder.execute()
    except APIError as exc:
        raise _translate(exc, context) from exc
    except Exception as exc:  # network errors, JSON parse errors, etc.
        raise RepositoryError(f"{context} failed: {exc}") from exc

    data = getattr(response, "data", None)
    if data is None:
        return []
    if isinstance(data, dict):
        return [data]
    return list(data)


# ---------------------------------------------------------------------------
# Argument validation
# ---------------------------------------------------------------------------
def require_text(value: Any, field_name: str, *, min_len: int = 1, max_len: int = 100_000) -> str:
    if not isinstance(value, str):
        raise ValidationError(f"{field_name} must be a string; got {type(value).__name__}")
    text = value.strip()
    if len(text) < min_len:
        raise ValidationError(f"{field_name} must not be empty")
    if len(text) > max_len:
        raise ValidationError(f"{field_name} is too long ({len(text)} > {max_len})")
    return text


def require_uuid(value: Any, field_name: str) -> str:
    if value is None:
        raise ValidationError(f"{field_name} must not be empty")
    try:
        return str(uuid.UUID(str(value)))
    except (ValueError, AttributeError, TypeError) as exc:
        raise ValidationError(f"{field_name} is not a valid UUID: {value!r}") from exc


def utc_now_iso() -> str:
    """The current UTC time as an ISO 8601 string.

    Why not "now()": PostgREST request bodies are JSON values and do not execute SQL functions;
    writing the string "now()" into a timestamptz column directly would raise a type error.
    """
    return datetime.now(timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# Generic CRUD primitives
# ---------------------------------------------------------------------------
def get_table(name: str):
    """Get a table builder. Table names must come from constants in this package."""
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
    """Insert a row and read it back.

    The primary key is generated client-side so that even if postgrest is configured not to return a
    representation, the newly written row can still be reliably read back by id.
    """
    data = dict(payload)
    data.setdefault(id_field, str(uuid.uuid4()))
    _execute(get_table(table).insert(data), context)

    row = fetch_one(table, {id_field: data[id_field]}, f"{context} (read-back)")
    if row is None:
        raise RepositoryError(f"{context} failed: could not read back the record after writing, id={data[id_field]}")
    return row


def update_rows(
    table: str,
    payload: Mapping[str, Any],
    match: Mapping[str, Any],
    context: str,
) -> list[dict[str, Any]]:
    if not match:
        raise ValidationError(f"{context} refused: at least one filter condition is required")
    if not payload:
        raise ValidationError(f"{context} refused: there are no fields to update")

    builder = get_table(table).update(dict(payload))
    for key, value in match.items():
        builder = builder.eq(key, value)
    _execute(builder, context)
    return fetch_rows(table, match, f"{context} (read-back)")


def delete_rows(table: str, match: Mapping[str, Any], context: str) -> int:
    """Delete matching rows and return the actual affected row count.

    Read first, then delete: this makes the return value reliable (postgrest does not return deleted rows
    under some configurations) and also ensures the filter really matched the current owner's data.
    """
    if not match:
        raise ValidationError(f"{context} refused: deletion without a filter condition is forbidden")

    existing = fetch_rows(table, match, f"{context} (pre-delete check)")
    if not existing:
        return 0

    builder = get_table(table).delete()
    for key, value in match.items():
        builder = builder.eq(key, value)
    _execute(builder, context)

    remaining = fetch_rows(table, match, f"{context} (post-delete check)")
    return len(existing) - len(remaining)


def whitelist_fields(
    payload: Mapping[str, Any],
    allowed: Iterable[str],
    context: str,
) -> dict[str, Any]:
    """Keep only updatable fields, preventing callers from corrupting data by passing owner_id / id."""
    allowed_set = set(allowed)
    unknown = set(payload) - allowed_set
    if unknown:
        raise ValidationError(
            f"{context} received non-updatable fields: {', '.join(sorted(unknown))}; "
            f"allowed fields: {', '.join(sorted(allowed_set))}"
        )
    return dict(payload)


def ensure_sequence_non_empty(values: Sequence[Any], field_name: str) -> None:
    if not values:
        raise ValidationError(f"{field_name} must not be empty")
