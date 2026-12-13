"""统一配置读取。

优先级：Streamlit secrets  >  环境变量  >  项目根目录 .env

安全约定：
  * 任何密钥都只在运行期读取，禁止写死在代码里。
  * 本模块只提供「服务端」密钥，永远不要在浏览器端渲染或返回。
  * 日志里只打印密钥的指纹（前缀 + 角色），不打印完整值。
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
#: 单文件上传上限。需求定为 50 MB；Supabase 桶的 file_size_limit 也是 50 MB。
DEFAULT_MAX_UPLOAD_MB = 50
#: 项目课件总容量（应用级限制，不是 Supabase 官方配额）
DEFAULT_STORAGE_TOTAL_MB = 1024
#: 上传前的容量预留有效期（秒），进程崩溃后自动回收
DEFAULT_RESERVATION_TTL_SECONDS = 900
#: 已用空间缓存秒数（避免每次 rerun 都查库）
DEFAULT_USAGE_CACHE_SECONDS = 60

#: 允许上传的扩展名 -> 规范 MIME
ALLOWED_EXTENSIONS: dict[str, str] = {
    "pdf": "application/pdf",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "txt": "text/plain",
    "md": "text/markdown",
}

_TRUE_VALUES = {"1", "true", "yes", "on"}

#: 模板占位符标记，命中即视为「尚未填写真实配置」
_PLACEHOLDER_MARKERS = ("YOUR", "PASTE", "CHANGE_ME", "TODO")


def looks_like_placeholder(value: str) -> bool:
    """判断配置值是否仍是示例里的占位符（如 YOUR_SERVER_SIDE_SECRET_KEY）。"""
    text = (value or "").strip()
    if not text:
        return True
    upper = text.upper()
    return any(marker in upper for marker in _PLACEHOLDER_MARKERS)


class ConfigurationError(RuntimeError):
    """配置缺失或不合法。"""


@dataclass(frozen=True)
class Settings:
    """运行期不可变配置。"""

    supabase_url: str
    supabase_key: str
    bucket: str = DEFAULT_BUCKET
    max_upload_bytes: int = DEFAULT_MAX_UPLOAD_MB * 1024 * 1024
    allowed_extensions: Mapping[str, str] = field(
        default_factory=lambda: dict(ALLOWED_EXTENSIONS)
    )

    # --- 第二阶段：设备身份 ---
    auth_cookie_name: str = "cr_agent_dt"
    auth_token_ttl_days: int = 30
    auth_persistence_mode: str = "cookie"  # cookie | query | both
    auth_bootstrap_key: str = ""

    # --- 第四阶段：存储容量（应用级限制）---
    #: 项目课件总容量上限（字节）。默认 1 GB。
    storage_total_bytes: int = DEFAULT_STORAGE_TOTAL_MB * 1024 * 1024
    #: 上传预留有效期（秒）
    storage_reservation_ttl_seconds: int = DEFAULT_RESERVATION_TTL_SECONDS
    #: 已用空间缓存秒数；0 表示不缓存
    storage_usage_cache_seconds: int = DEFAULT_USAGE_CACHE_SECONDS

    @property
    def storage_total_mb(self) -> float:
        return round(self.storage_total_bytes / (1024 * 1024), 2)

    @property
    def max_upload_mb(self) -> float:
        return round(self.max_upload_bytes / (1024 * 1024), 2)

    # --- 第五阶段：扫码绑定设备 ---
    #: 二维码里使用的对外地址；为空时从当前请求的 URL 推导
    app_base_url: str = ""
    #: 扫码票据有效期（秒），默认 5 分钟
    bind_ticket_ttl_seconds: int = 300
    #: 同一 Owner 同时最多几个未完成的扫码票据
    bind_ticket_active_limit: int = 3

    @property
    def key_role(self) -> str:
        """判断密钥角色：service_role / anon / unknown。"""
        return detect_key_role(self.supabase_key)

    @property
    def is_server_key(self) -> bool:
        """是否为服务端密钥。anon key 无法写库（RLS + 已 revoke 权限）。"""
        return self.key_role == "service_role"

    def assert_ready(self) -> None:
        """在真正发起网络请求前做一次显式校验。"""
        if not self.supabase_url or not self.supabase_key:
            raise ConfigurationError(
                "缺少 Supabase 配置。请设置 SUPABASE_URL 与 SUPABASE_KEY：\n"
                "  云端：App → Settings → Secrets\n"
                "  本地：复制 .streamlit/secrets.toml.example 为 "
                ".streamlit/secrets.toml，或设置同名环境变量"
            )
        if looks_like_placeholder(self.supabase_url) or looks_like_placeholder(self.supabase_key):
            raise ConfigurationError(
                "Supabase 配置仍是模板占位符（含 YOUR / PASTE / CHANGE_ME 等标记）。\n"
                "请打开 .streamlit/secrets.toml，把 SUPABASE_URL 与 SUPABASE_KEY "
                "替换为 Dashboard → Project Settings → API 里的真实值。"
            )
        if not self.supabase_url.startswith("https://"):
            raise ConfigurationError(
                f"SUPABASE_URL 格式可疑（应以 https:// 开头）：{self.supabase_url!r}"
            )
        if self.key_role == "anon":
            logger.warning(
                "检测到 SUPABASE_KEY 是 anon/publishable key。"
                "本应用的所有表已开启 RLS 并回收 anon 权限，使用 anon key 将无法读写。"
                "请在服务端使用 service_role / sb_secret_ key。"
            )


# ---------------------------------------------------------------------------
# 配置来源
# ---------------------------------------------------------------------------
def _streamlit_secrets() -> dict[str, Any]:
    """读取 st.secrets；不在 Streamlit 运行期或无 secrets 文件时返回空 dict。

    注意：Streamlit 把「文件不存在」和「TOML 语法错误」都包装成
    StreamlitSecretNotFoundError。这里只在真正解析失败时记录警告，
    避免「配置写错」被误判为「配置缺失」。
    """
    try:
        import streamlit as st  # 延迟导入，避免命令行测试时强依赖
    except Exception:  # pragma: no cover - streamlit 一定在依赖里
        return {}
    try:
        secrets = st.secrets
        return {str(k): secrets[k] for k in secrets}
    except Exception as exc:
        message = str(exc)
        if "Cannot overwrite" in message or "parsing secrets file" in message.lower():
            logger.error(
                "secrets.toml 解析失败（不是文件缺失）：%s\n"
                "常见原因：同一个键写了两次（如模板占位符没删掉又追加了真值）、"
                "值没有用双引号包住、或含未转义的特殊字符。",
                message,
            )
        return {}


def _dotenv_values(project_root: Path | None = None) -> dict[str, str]:
    """可选地读取 .env（python-dotenv 未安装时静默跳过）。"""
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
# 密钥角色识别（用于安全提示，不做鉴权）
# ---------------------------------------------------------------------------
def detect_key_role(key: str) -> str:
    """识别 Supabase 密钥角色。

    新版密钥：sb_secret_*（服务端）、sb_publishable_*（客户端）
    旧版密钥：JWT，payload.role 为 service_role 或 anon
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
    """日志安全的密钥指纹。"""
    if not value:
        return "<empty>"
    if len(value) <= 8:
        return "****"
    return f"{value[:6]}…{value[-4:]} (len={len(value)})"


# ---------------------------------------------------------------------------
# 对外入口
# ---------------------------------------------------------------------------
@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """读取并缓存配置。修改 secrets 后需调用 clear_settings_cache()。"""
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
    # 50 MB 是需求给定的硬上限，也等于 Supabase 桶的 file_size_limit
    max_mb = max(1.0, min(max_mb, DEFAULT_MAX_UPLOAD_MB))

    # --- 第四阶段：项目总容量（应用级限制）---
    raw_total = _first(
        os.environ.get("STORAGE_TOTAL_MB"),
        secrets.get("STORAGE_TOTAL_MB"),
        dotenv.get("STORAGE_TOTAL_MB"),
    )
    try:
        total_mb = float(raw_total) if raw_total else DEFAULT_STORAGE_TOTAL_MB
    except ValueError:
        total_mb = DEFAULT_STORAGE_TOTAL_MB
    total_mb = max(1.0, min(total_mb, 1024.0 * 1024))  # 上限 1 TB，防误配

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

    # --- 第二阶段：设备身份配置（全部有默认值，不填也能跑）---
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
        logger.warning("AUTH_PERSISTENCE_MODE=%r 不合法，回退为 cookie", mode)
        mode = "cookie"

    bootstrap_key = _first(
        os.environ.get("AUTH_BOOTSTRAP_KEY"),
        secrets.get("AUTH_BOOTSTRAP_KEY"),
        dotenv.get("AUTH_BOOTSTRAP_KEY"),
    )

    # --- 第五阶段：扫码绑定 ---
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
        "配置已加载：url=%s key=%s role=%s bucket=%s max_upload=%dMB "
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
        "已设置" if settings.auth_bootstrap_key else "未设置",
        int(total_mb),
        reservation_ttl,
        usage_cache,
    )
    return settings


def clear_settings_cache() -> None:
    """清空配置缓存（测试或 Secrets 变更后调用）。"""
    get_settings.cache_clear()


def read_secret(name: str, default: str = "") -> str:
    """读取单个配置项：环境变量 > Streamlit secrets > .env。

    Agents 需要读取 LLM 相关配置，而它们未必在 Settings 里被显式建模，
    因此提供一个通用的读取入口，避免各处重复实现优先级。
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
