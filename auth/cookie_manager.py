"""浏览器凭证持久化（Cookie 优先，URL 参数兜底）。

Streamlit 的限制（必须知情）：
  * 官方 **没有写 Cookie 的 API**。`st.context.cookies` 只读，用于读取
    浏览器随请求带来的 Cookie。
  * 因此写入采用注入一段 JS 的方式（`components.html` / `st.iframe`）。浏览器把
    这段 HTML 放在 iframe 中执行；同源 iframe 写 `document.cookie` 会被记到
    应用域名下，后续请求即可读到。
  * **Streamlit Community Cloud 的重要限制**：应用会被嵌入到
    `*.streamlit.app` 的**跨站 iframe** 中（第三方上下文）。Chrome 在第三方
    上下文中会拦截存储访问，此时 `document.cookie` 写入与
    `st.context.cookies` 读取都可能**静默失败**——所以不能假设写成功。
  * 因此本模块新增 `verify_cookie_written()`：写入后让浏览器回读确认；
    若确认不了，就自动降级为 URL 参数模式（`?cr_agent_dt=...`），
    保证浏览器总能进入应用。
  * 由于是 JS 写入，Cookie **无法设置为 HttpOnly**（这是一个真实的安全
    折中：XSS 可读走 Token）。缓解手段是 Token 可撤销、有前缀、
    并且可随时在"设备管理"里吊销。

安全属性：
  * SameSite=Lax（阻止跨站 POST 携带）
  * Path=/
  * Max-Age 由 DEVICE_TOKEN_TTL_DAYS 控制（默认 30 天）
  * 仅在检测到 HTTPS 时追加 Secure
"""

from __future__ import annotations

import json
import logging

from config.settings import get_settings

logger = logging.getLogger(__name__)

COOKIE_PATH = "/"

MODE_COOKIE = "cookie"
MODE_QUERY = "query"
MODE_BOTH = "both"
VALID_MODES = {MODE_COOKIE, MODE_QUERY, MODE_BOTH}

#: 前台回读 Cookie 的 JS 会把结果写到这个查询参数（等浏览器下一次请求带回来）
_PROBE_PARAM = "_ck"


# ---------------------------------------------------------------------------
# 读取
# ---------------------------------------------------------------------------
def read_token() -> str | None:
    """按优先级读取设备 Token：Cookie → URL 参数。"""
    if not _runtime_available():
        return None
    name = get_settings().auth_cookie_name

    value = _from_cookies(name)
    if value:
        return value
    return _from_query(name)


def read_token_with_source() -> tuple[str | None, str | None]:
    """返回 (token, 来源)，来源为 cookie / query / None。"""
    if not _runtime_available():
        return None, None
    name = get_settings().auth_cookie_name
    value = _from_cookies(name)
    if value:
        return value, "cookie"
    value = _from_query(name)
    if value:
        return value, "query"
    return None, None


def _runtime_available() -> bool:
    """是否运行在 `streamlit run` 里。

    在纯命令行（例如测试脚本）访问 st.context 只会刷一堆
    "missing ScriptRunContext" 警告，这里提前短路。
    """
    try:
        from streamlit.runtime import exists

        return bool(exists())
    except Exception:  # noqa: BLE001
        return False


def _from_cookies(name: str) -> str | None:
    try:
        import streamlit as st

        cookies = st.context.cookies
        if not cookies:
            return None
        value = cookies.get(name) if hasattr(cookies, "get") else cookies[name]
        return str(value).strip() or None
    except Exception:  # noqa: BLE001 - 非 Streamlit 运行期
        return None


def _from_query(name: str) -> str | None:
    try:
        import streamlit as st

        raw = st.query_params.get(name)
        if isinstance(raw, list):
            raw = raw[0] if raw else None
        return str(raw).strip() if raw else None
    except Exception:  # noqa: BLE001
        return None


# ---------------------------------------------------------------------------
# 写入
# ---------------------------------------------------------------------------
def persist_token(token: str, *, mode: str | None = None) -> str:
    """把设备 Token 写入浏览器，返回实际使用的模式。

    这里只是“尝试写 Cookie 并把 Token 放进 URL（如需要）”，
    是否真的写进 Cookie 需要下一次请求回来用 `cookie.is_verified` 判断。
    """
    settings = get_settings()
    chosen = (mode or settings.auth_persistence_mode or MODE_COOKIE).lower()
    if chosen not in VALID_MODES:
        chosen = MODE_COOKIE
    if not token:
        return chosen

    if chosen in (MODE_COOKIE, MODE_BOTH):
        _write_cookie(token, max_age_seconds=settings.auth_token_ttl_days * 86400)
    if chosen in (MODE_QUERY, MODE_BOTH):
        _write_query(token)
    return chosen


def cookie_present() -> bool:
    """当前请求里是否带上了我们自己的 Cookie（不关心 Token 内容）。"""
    if not _runtime_available():
        return False
    return bool(_from_cookies(get_settings().auth_cookie_name))


def remove_query_token() -> None:
    """把地址栏里的设备 Token 参数删掉（Cookie 已经可用时调用）。"""
    try:
        import streamlit as st

        name = get_settings().auth_cookie_name
        if name in st.query_params:
            del st.query_params[name]
    except Exception:  # noqa: BLE001
        pass


def clear_token() -> None:
    """清除浏览器凭证（退出/解绑当前设备时使用）。"""
    if not _runtime_available():
        return
    name = get_settings().auth_cookie_name
    _expire_cookie(name)
    try:
        import streamlit as st

        if name in st.query_params:
            del st.query_params[name]
    except Exception:  # noqa: BLE001
        pass


def _write_cookie(token: str, *, max_age_seconds: int) -> None:
    name = get_settings().auth_cookie_name
    secure = "; Secure" if _is_https() else ""
    cookie = (
        f"{name}={token}; path={COOKIE_PATH}; "
        f"max-age={max(60, int(max_age_seconds))}; SameSite=Lax{secure}"
    )
    # 写入后再读一次，确认浏览器确实接受了 Cookie：
    # 若 iframe 的 JS 被拦截 / 第三方存储被禁用，写入会静默失败，
    # 这里立刻把“待验证的 Token”记到 session_state，下一次 rerun 验证。
    js = (
        f"try {{ document.cookie = {json.dumps(cookie)}; "
        f"var _ok = (document.cookie || '').indexOf({json.dumps(name + '=' + token)}) >= 0; "
        f"if (!_ok) {{ console.warn('cookie write was blocked by the browser'); }} }} "
        "catch (e) { console.warn('cookie write failed', e); }"
    )
    _run_js(js)
    _remember_cookie_probe(token)


def _remember_cookie_probe(token: str) -> None:
    """记录“刚尝试写过哪个 Token 的 Cookie”，下一次 rerun 用来验证。"""
    try:
        import streamlit as st

        st.session_state["_cookie_probe_token"] = token
    except Exception:  # noqa: BLE001
        pass


def cookie_is_verified() -> bool | None:
    """下一次 rerun 时调用：这次请求有没有带上刚写的 Cookie？

    返回：
      True  —— Cookie 生效（st.context.cookies 里读到了同一个 Token）
      False —— Cookie 没生效（浏览器拦截了第三方 Cookie / JS 未执行）
      None  —— 没有待验证的写入
    """
    try:
        import streamlit as st

        expected = st.session_state.get("_cookie_probe_token")
        if not expected:
            return None
        actual = _from_cookies(get_settings().auth_cookie_name)
        st.session_state.pop("_cookie_probe_token", None)
        return bool(actual) and actual == expected
    except Exception:  # noqa: BLE001
        return None



def _expire_cookie(name: str) -> None:
    secure = "; Secure" if _is_https() else ""
    cookie = f"{name}=; path={COOKIE_PATH}; max-age=0; SameSite=Lax{secure}"
    _run_js(f"document.cookie = {json.dumps(cookie)};")


def _write_query(token: str) -> None:
    try:
        import streamlit as st

        st.query_params[get_settings().auth_cookie_name] = token
    except Exception as exc:  # noqa: BLE001
        logger.warning("写入 URL 参数失败：%s", exc)


def _run_js(js: str) -> None:
    """在 iframe 中执行一小段 JS（高度 0，不占版面）。"""
    try:
        try:
            import streamlit as st

            # 新版本优先用 st.iframe（components.html 已标记 deprecated）
            iframe = getattr(st, "iframe", None)
            if callable(iframe):
                iframe(f"<script>{js}</script>", height=0, width=0)
                return
        except Exception:  # noqa: BLE001
            pass

        import streamlit.components.v1 as components

        components.html(f"<script>{js}</script>", height=0, width=0)
    except Exception as exc:  # noqa: BLE001 - 非 Streamlit 环境
        logger.warning("执行 Cookie 写入脚本失败：%s", exc)


def _is_https() -> bool:
    """判断当前是否 HTTPS（决定是否追加 Secure 属性）。"""
    if not _runtime_available():
        return False
    try:
        import streamlit as st

        headers = st.context.headers
        proto = (headers.get("X-Forwarded-Proto") or "").lower()
        if proto:
            return proto == "https"
        origin = (headers.get("Origin") or "").lower()
        if origin:
            return origin.startswith("https://")
        # 兜底：st.context.url 就是 https://...
        url = (st.context.url or "").lower()
        if url.startswith("https://"):
            return True
    except Exception:  # noqa: BLE001
        return False
    return False


# ---------------------------------------------------------------------------
# 诊断
# ---------------------------------------------------------------------------
def diagnose() -> dict[str, object]:
    """返回凭证相关的诊断信息，便于排查"刷新后掉登录"。"""
    settings = get_settings()
    name = settings.auth_cookie_name
    cookie_value = _from_cookies(name) if _runtime_available() else None
    query_value = _from_query(name) if _runtime_available() else None
    return {
        "cookie_name": name,
        "persistence_mode": settings.auth_persistence_mode,
        "token_ttl_days": settings.auth_token_ttl_days,
        "cookie_present": bool(cookie_value),
        "query_present": bool(query_value),
        "https": _is_https(),
        "source": "cookie" if cookie_value else ("query" if query_value else None),
    }


__all__ = [
    "COOKIE_PATH",
    "MODE_BOTH",
    "MODE_COOKIE",
    "MODE_QUERY",
    "VALID_MODES",
    "clear_token",
    "cookie_is_verified",
    "cookie_present",
    "diagnose",
    "persist_token",
    "read_token",
    "read_token_with_source",
    "remove_query_token",
]
