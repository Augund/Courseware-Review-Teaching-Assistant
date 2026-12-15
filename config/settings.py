"""Unified configuration reader.

Priority: Streamlit secrets  >  environment variables  >  project-root .env

Security conventions:
  * Any secret is read only at runtime and must never be hard-coded in source.
  * This module exposes "server-side" secrets only; never render or return them in the browser.
  * Logs print only a fingerprint of a secret (prefix + role), never the full value.
"""

from __future__ import annotations

import base64
import json
import logging
import os
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any, Mapping

logger = logging.getLogger(__name__)

DEFAULT_BUCKET = "study-materials"
#: Per-file upload limit. The requirement sets 50 MB; the Supabase bucket's file_size_limit is also 50 MB.
DEFAULT_MAX_UPLOAD_MB = 50
#: Total courseware capacity for the project (application-level limit, not a Supabase official quota)
DEFAULT_STORAGE_TOTAL_MB = 1024
#: Lifetime of a capacity reservation before upload (seconds); reclaimed automatically after a process crash
DEFAULT_RESERVATION_TTL_SECONDS = 900
#: Seconds to cache used storage (avoids hitting the database on every rerun)
DEFAULT_USAGE_CACHE_SECONDS = 60

#: Allowed upload extensions -> canonical MIME
ALLOWED_EXTENSIONS: dict[str, str] = {
    "pdf": "application/pdf",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "txt": "text/plain",
    "md": "text/markdown",
}

_TRUE_VALUES = {"1", "true", "yes", "on"}

#: Template placeholder markers; a match means "the real configuration has not been filled in yet"
_PLACEHOLDER_MARKERS = ("YOUR", "PASTE", "CHANGE_ME", "TODO")


def looks_like_placeholder(value: str) -> bool:
    """Return whether a configuration value is still a template placeholder (e.g. YOUR_SERVER_SIDE_SECRET_KEY)."""
    text = (value or "").strip()
    if not text:
        return True
    upper = text.upper()
    return any(marker in upper for marker in _PLACEHOLDER_MARKERS)


class ConfigurationError(RuntimeError):
    """Configuration is missing or invalid."""


@dataclass(frozen=True)
class Settings:
    """Immutable runtime configuration."""

    supabase_url: str
    supabase_key: str
    bucket: str = DEFAULT_BUCKET
    max_upload_bytes: int = DEFAULT_MAX_UPLOAD_MB * 1024 * 1024
    allowed_extensions: Mapping[str, str] = field(
        default_factory=lambda: dict(ALLOWED_EXTENSIONS)
    )

    # --- Phase 2: device identity ---
    auth_cookie_name: str = "cr_agent_dt"
    auth_token_ttl_days: int = 30
    auth_persistence_mode: str = "cookie"  # cookie | query | both
    auth_bootstrap_key: str = ""

    # --- Phase 4: storage capacity (application-level limit) ---
    #: Total courseware capacity limit (bytes). Defaults to 1 GB.
    storage_total_bytes: int = DEFAULT_STORAGE_TOTAL_MB * 1024 * 1024
    #: Lifetime of an upload reservation (seconds)
    storage_reservation_ttl_seconds: int = DEFAULT_RESERVATION_TTL_SECONDS
    #: Seconds to cache used storage; 0 disables caching
    storage_usage_cache_seconds: int = DEFAULT_USAGE_CACHE_SECONDS

    @property
    def storage_total_mb(self) -> float:
        return round(self.storage_total_bytes / (1024 * 1024), 2)

    @property
    def max_upload_mb(self) -> float:
        return round(self.max_upload_bytes / (1024 * 1024), 2)

    # --- Phase 5: QR-code device binding ---
    #: Public base URL used in the QR code; derived from the current request URL when empty
    app_base_url: str = ""
    #: Lifetime of a scan ticket (seconds); defaults to 5 minutes
    bind_ticket_ttl_seconds: int = 300
    #: Maximum number of unfinished scan tickets per Owner at the same time
    bind_ticket_active_limit: int = 3

    @property
    def key_role(self) -> str:
        """Determine the key role: service_role / anon / unknown."""
        return detect_key_role(self.supabase_key)

    @property
    def is_server_key(self) -> bool:
        """Whether this is a server-side key. anon keys cannot write (RLS + revoked privileges)."""
        return self.key_role == "service_role"

    def assert_ready(self) -> None:
        """Perform an explicit check before any network request is made."""
        if not self.supabase_url or not self.supabase_key:
            raise ConfigurationError(
                "Missing Supabase configuration. Please set SUPABASE_URL and SUPABASE_KEY:\n"
                "  Cloud: App → Settings → Secrets\n"
                "  Local: copy .streamlit/secrets.toml.example to "
                ".streamlit/secrets.toml, or set environment variables with the same names"
            )
        if looks_like_placeholder(self.supabase_url) or looks_like_placeholder(self.supabase_key):
            raise ConfigurationError(
                "Supabase configuration still contains template placeholders (markers such as YOUR / PASTE / CHANGE_ME).\n"
                "Open .streamlit/secrets.toml and replace SUPABASE_URL and SUPABASE_KEY "
                "with the real values from Dashboard → Project Settings → API."
            )
        if not self.supabase_url.startswith("https://"):
            raise ConfigurationError(
                f"SUPABASE_URL looks suspicious (should start with https://): {self.supabase_url!r}"
            )
        if self.key_role == "anon":
            logger.warning(
                "SUPABASE_KEY is an anon/publishable key. "
                "All tables in this app have RLS enabled and anon privileges revoked, so an anon key cannot read or write. "
                "Please use a service_role / sb_secret_ key on the server side."
            )


# ---------------------------------------------------------------------------
# Configuration sources
# ---------------------------------------------------------------------------
def _streamlit_secrets() -> dict[str, Any]:
    """Read st.secrets; return an empty dict outside Streamlit or without a secrets file.

    Note: Streamlit wraps both "file missing" and "TOML syntax error" in
    StreamlitSecretNotFoundError. A warning is logged only on a real parse failure,
    so a misconfigured file is not mistaken for a missing one.
    """
    try:
        import streamlit as st  # Deferred import so command-line tests do not depend on it
    except Exception:  # pragma: no cover - streamlit is always in requirements
        return {}
    try:
        secrets = st.secrets
        return {str(k): secrets[k] for k in secrets}
    except Exception as exc:
        message = str(exc)
        if "Cannot overwrite" in message or "parsing secrets file" in message.lower():
            logger.error(
                "Failed to parse secrets.toml (the file is not missing): %s\n"
                "Common causes: the same key is written twice (e.g. a template placeholder was not removed before adding the real value), "
                "a value is not wrapped in double quotes, or contains unescaped special characters.",
                message,
            )
        return {}


def _dotenv_values(project_root: Path | None = None) -> dict[str, str]:
    """Optionally read .env (silently skipped when python-dotenv is not installed)."""
    try:
        from dotenv import dotenv_values
    except ImportError:
        return {}
    root = project_root or Path(__file__).resolve().parents[1]
    env_file = root / ".env"
    if not env_file.exists():
        return {}
    try:
        raw = dotenv_values(env_file)
    except Exception:
        return {}
    return {k: v for k, v in raw.items() if v is not None}


def _as_str(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value).strip()


def _first(*candidates: Any) -> str:
    for candidate in candidates:
        text = _as_str(candidate)
        if text:
            return text
    return ""


# ---------------------------------------------------------------------------
# Key role detection (for security hints only, not used for authorization)
# ---------------------------------------------------------------------------
def detect_key_role(key: str) -> str:
    """Detect the Supabase key role.

    New-style keys: sb_secret_* (server), sb_publishable_* (client)
    Legacy keys: JWT whose payload.role is service_role or anon
    """
    key = (key or "").strip()
    if not key:
        return "unknown"
    if key.startswith("sb_secret_"):
        return "service_role"
    if key.startswith("sb_publishable_"):
        return "anon"

    parts = key.split(".")
    if len(parts) != 3:
        return "unknown"
    payload_b64 = parts[1]
    padding = "=" * (-len(payload_b64) % 4)
    try:
        decoded = base64.urlsafe_b64decode(payload_b64 + padding)
        payload = json.loads(decoded)
    except Exception:
        return "unknown"
    role = payload.get("role")
    if role in {"service_role", "anon", "authenticated"}:
        return str(role)
    return "unknown"


def mask_secret(value: str) -> str:
    """A log-safe secret fingerprint."""
    if not value:
        return "<empty>"
    if len(value) <= 8:
        return "****"
    return f"{value[:6]}…{value[-4:]} (len={len(value)})"


# ---------------------------------------------------------------------------
# Public entry points
# ---------------------------------------------------------------------------
@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Read and cache configuration. Call clear_settings_cache() after changing secrets."""
    secrets = _streamlit_secrets()
    dotenv = _dotenv_values()

    url = _first(
        os.environ.get("SUPABASE_URL"),
        secrets.get("SUPABASE_URL"),
        dotenv.get("SUPABASE_URL"),
    )
    key = _first(
        os.environ.get("SUPABASE_KEY"),
        secrets.get("SUPABASE_KEY"),
        dotenv.get("SUPABASE_KEY"),
    )
    bucket = _first(
        os.environ.get("SUPABASE_BUCKET"),
        secrets.get("SUPABASE_BUCKET"),
        dotenv.get("SUPABASE_BUCKET"),
    ) or DEFAULT_BUCKET

    raw_mb = _first(
        os.environ.get("MAX_UPLOAD_MB"),
        secrets.get("MAX_UPLOAD_MB"),
        dotenv.get("MAX_UPLOAD_MB"),
    )
    try:
        max_mb = float(raw_mb) if raw_mb else DEFAULT_MAX_UPLOAD_MB
    except ValueError:
        max_mb = DEFAULT_MAX_UPLOAD_MB
    # 50 MB is the hard limit set by the requirements and also equals the Supabase bucket's file_size_limit
    max_mb = max(1.0, min(max_mb, DEFAULT_MAX_UPLOAD_MB))

    # --- Phase 4: total project capacity (application-level limit) ---
    raw_total = _first(
        os.environ.get("STORAGE_TOTAL_MB"),
        secrets.get("STORAGE_TOTAL_MB"),
        dotenv.get("STORAGE_TOTAL_MB"),
    )
    try:
        total_mb = float(raw_total) if raw_total else DEFAULT_STORAGE_TOTAL_MB
    except ValueError:
        total_mb = DEFAULT_STORAGE_TOTAL_MB
    total_mb = max(1.0, min(total_mb, 1024.0 * 1024))  # Cap at 1 TB to guard against misconfiguration

    raw_reservation = _first(
        os.environ.get("STORAGE_RESERVATION_TTL_SECONDS"),
        secrets.get("STORAGE_RESERVATION_TTL_SECONDS"),
        dotenv.get("STORAGE_RESERVATION_TTL_SECONDS"),
    )
    try:
        reservation_ttl = int(raw_reservation) if raw_reservation else DEFAULT_RESERVATION_TTL_SECONDS
    except ValueError:
        reservation_ttl = DEFAULT_RESERVATION_TTL_SECONDS
    reservation_ttl = max(60, min(reservation_ttl, 3600))

    raw_cache = _first(
        os.environ.get("STORAGE_USAGE_CACHE_SECONDS"),
        secrets.get("STORAGE_USAGE_CACHE_SECONDS"),
        dotenv.get("STORAGE_USAGE_CACHE_SECONDS"),
    )
    try:
        usage_cache = int(raw_cache) if raw_cache else DEFAULT_USAGE_CACHE_SECONDS
    except ValueError:
        usage_cache = DEFAULT_USAGE_CACHE_SECONDS
    usage_cache = max(0, min(usage_cache, 600))

    # --- Phase 2: device identity configuration (all have defaults, works without setting them) ---
    auth_cookie_name = (
        _first(
            os.environ.get("AUTH_COOKIE_NAME"),
            secrets.get("AUTH_COOKIE_NAME"),
            dotenv.get("AUTH_COOKIE_NAME"),
        )
        or "cr_agent_dt"
    )

    raw_ttl = _first(
        os.environ.get("DEVICE_TOKEN_TTL_DAYS"),
        secrets.get("DEVICE_TOKEN_TTL_DAYS"),
        dotenv.get("DEVICE_TOKEN_TTL_DAYS"),
    )
    try:
        ttl_days = int(raw_ttl) if raw_ttl else 30
    except ValueError:
        ttl_days = 30
    ttl_days = max(1, min(ttl_days, 365))

    mode = (
        _first(
            os.environ.get("AUTH_PERSISTENCE_MODE"),
            secrets.get("AUTH_PERSISTENCE_MODE"),
            dotenv.get("AUTH_PERSISTENCE_MODE"),
        )
        or "cookie"
    ).lower()
    if mode not in {"cookie", "query", "both"}:
        logger.warning("AUTH_PERSISTENCE_MODE=%r is invalid, falling back to cookie", mode)
        mode = "cookie"

    bootstrap_key = _first(
        os.environ.get("AUTH_BOOTSTRAP_KEY"),
        secrets.get("AUTH_BOOTSTRAP_KEY"),
        dotenv.get("AUTH_BOOTSTRAP_KEY"),
    )

    # --- Phase 5: QR-code binding ---
    app_base_url = _first(
        os.environ.get("APP_BASE_URL"),
        secrets.get("APP_BASE_URL"),
        dotenv.get("APP_BASE_URL"),
    ).rstrip("/")

    raw_bind_ttl = _first(
        os.environ.get("BIND_TICKET_TTL_SECONDS"),
        secrets.get("BIND_TICKET_TTL_SECONDS"),
        dotenv.get("BIND_TICKET_TTL_SECONDS"),
    )
    try:
        bind_ttl = int(raw_bind_ttl) if raw_bind_ttl else 300
    except ValueError:
        bind_ttl = 300
    bind_ttl = max(60, min(bind_ttl, 1800))

    raw_bind_limit = _first(
        os.environ.get("BIND_TICKET_ACTIVE_LIMIT"),
        secrets.get("BIND_TICKET_ACTIVE_LIMIT"),
        dotenv.get("BIND_TICKET_ACTIVE_LIMIT"),
    )
    try:
        bind_limit = int(raw_bind_limit) if raw_bind_limit else 3
    except ValueError:
        bind_limit = 3
    bind_limit = max(1, min(bind_limit, 10))

    settings = Settings(
        supabase_url=url,
        supabase_key=key,
        bucket=bucket,
        max_upload_bytes=int(max_mb * 1024 * 1024),
        auth_cookie_name=auth_cookie_name,
        auth_token_ttl_days=ttl_days,
        auth_persistence_mode=mode,
        auth_bootstrap_key=bootstrap_key,
        storage_total_bytes=int(total_mb * 1024 * 1024),
        storage_reservation_ttl_seconds=reservation_ttl,
        storage_usage_cache_seconds=usage_cache,
        app_base_url=app_base_url,
        bind_ticket_ttl_seconds=bind_ttl,
        bind_ticket_active_limit=bind_limit,
    )
    logger.info(
        "Configuration loaded: url=%s key=%s role=%s bucket=%s max_upload=%dMB "
        "auth_cookie=%s ttl=%dd mode=%s bootstrap_key=%s "
        "storage_total=%sMB reservation_ttl=%ds usage_cache=%ds",
        settings.supabase_url or "<empty>",
        mask_secret(settings.supabase_key),
        settings.key_role,
        settings.bucket,
        int(max_mb),
        settings.auth_cookie_name,
        settings.auth_token_ttl_days,
        settings.auth_persistence_mode,
        "set" if settings.auth_bootstrap_key else "not set",
        int(total_mb),
        reservation_ttl,
        usage_cache,
    )
    return settings


def clear_settings_cache() -> None:
    """Clear the configuration cache (call after tests or Secrets changes)."""
    get_settings.cache_clear()


def read_secret(name: str, default: str = "") -> str:
    """Read a single configuration value: env var > Streamlit secrets > .env.

    Agents need to read LLM-related configuration that may not be explicitly modeled
    in Settings, so a generic reader is provided to avoid repeating priority logic.
    """
    value = os.environ.get(name)
    if value:
        return str(value).strip()

    secrets = _streamlit_secrets()
    if secrets.get(name) is not None:
        return _as_str(secrets.get(name))

    dotenv = _dotenv_values()
    if dotenv.get(name) is not None:
        return _as_str(dotenv.get(name))

    return default
