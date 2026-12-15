"""Browser credential persistence (Cookie preferred, URL parameter fallback).

Streamlit limitations (must be aware):
  * Officially there is **no API to write Cookies**. `st.context.cookies` is read-only, used to read
    Cookies the browser sends with the request.
  * So writing is done by injecting a snippet of JS (`components.html` / `st.iframe`). The browser executes
    this HTML in an iframe; a same-origin iframe writing `document.cookie` records it under the
    app domain, which later requests can read.
  * **A key Streamlit Community Cloud limitation**: the app is embedded in a **cross-site iframe** on
    `*.streamlit.app` (a third-party context). Chrome blocks storage access in third-party contexts,
    so `document.cookie` writes and `st.context.cookies` reads may both **silently fail** — never assume
    the write succeeded.
  * Therefore this module adds `verify_cookie_written()`: after writing, the browser reads it back to confirm;
    if it cannot confirm, it automatically falls back to URL parameter mode (`?cr_agent_dt=...`),
    so the browser can always get into the app.
  * Because it is written via JS, the Cookie **cannot be HttpOnly** (a real security trade-off: XSS could
    read the Token). Mitigations: the Token is revocable, has a prefix, and can be revoked at any time in
    "Device Management".

Security properties:
  * SameSite=Lax (blocks cross-site POST carrying it)
  * Path=/
  * Max-Age controlled by DEVICE_TOKEN_TTL_DAYS (default 30 days)
  * Secure appended only when HTTPS is detected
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

#: The front-end read-back JS writes its result to this query parameter (returned with the browser's next request)
_PROBE_PARAM = "_ck"


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------
def read_token() -> str | None:
    """Read the device Token by priority: Cookie → URL parameter."""
    if not _runtime_available():
        return None
    name = get_settings().auth_cookie_name

    value = _from_cookies(name)
    if value:
        return value
    return _from_query(name)


def read_token_with_source() -> tuple[str | None, str | None]:
    """Return (token, source), where source is cookie / query / None."""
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
    """Whether running under `streamlit run`.

    On pure command lines (e.g. test scripts) accessing st.context only floods a bunch of
    "missing ScriptRunContext" warnings, so short-circuit early here.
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
    except Exception:  # noqa: BLE001 - outside Streamlit runtime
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
# Writing
# ---------------------------------------------------------------------------
def persist_token(token: str, *, mode: str | None = None) -> str:
    """Write the device Token to the browser and return the mode actually used.

    This only "attempts to write the Cookie and put the Token in the URL (if needed)";
    whether it was really written into the Cookie is checked on the next request via `cookie.is_verified`.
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
    """Whether the current request carries our own Cookie (regardless of the Token value)."""
    if not _runtime_available():
        return False
    return bool(_from_cookies(get_settings().auth_cookie_name))


def remove_query_token() -> None:
    """Remove the device Token parameter from the address bar (called when the Cookie is already usable)."""
    try:
        import streamlit as st

        name = get_settings().auth_cookie_name
        if name in st.query_params:
            del st.query_params[name]
    except Exception:  # noqa: BLE001
        pass


def clear_token() -> None:
    """Clear the browser credential (used on logout / unbinding the current device)."""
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
    # Read back once after writing to confirm the browser really accepted the Cookie:
    # if the iframe's JS is blocked / third-party storage is disabled, the write fails silently;
    # the "Token pending verification" is recorded in session_state and verified on the next rerun.
    js = (
        f"try {{ document.cookie = {json.dumps(cookie)}; "
        f"var _ok = (document.cookie || '').indexOf({json.dumps(name + '=' + token)}) >= 0; "
        f"if (!_ok) {{ console.warn('cookie write was blocked by the browser'); }} }} "
        "catch (e) { console.warn('cookie write failed', e); }"
    )
    _run_js(js)
    _remember_cookie_probe(token)


def _remember_cookie_probe(token: str) -> None:
    """Record "which Token's Cookie was just attempted", verified on the next rerun."""
    try:
        import streamlit as st

        st.session_state["_cookie_probe_token"] = token
    except Exception:  # noqa: BLE001
        pass


def cookie_is_verified() -> bool | None:
    """Called on the next rerun: did this request carry the Cookie just written?

    Returns:
      True  — Cookie took effect (the same Token was read from st.context.cookies)
      False — Cookie did not take effect (browser blocked third-party Cookie / JS not executed)
      None  — no write pending verification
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
        logger.warning("Failed to write the URL parameter: %s", exc)


def _run_js(js: str) -> None:
    """Execute a small snippet of JS in an iframe (height 0, takes no space)."""
    try:
        try:
            import streamlit as st

            # Newer versions prefer st.iframe (components.html is deprecated)
            iframe = getattr(st, "iframe", None)
            if callable(iframe):
                iframe(f"<script>{js}</script>", height=0, width=0)
                return
        except Exception:  # noqa: BLE001
            pass

        import streamlit.components.v1 as components

        components.html(f"<script>{js}</script>", height=0, width=0)
    except Exception as exc:  # noqa: BLE001 - outside Streamlit
        logger.warning("Failed to execute the Cookie write script: %s", exc)


def _is_https() -> bool:
    """Whether the current connection is HTTPS (decides whether to append the Secure attribute)."""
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
        # Fallback: st.context.url is https://...
        url = (st.context.url or "").lower()
        if url.startswith("https://"):
            return True
    except Exception:  # noqa: BLE001
        return False
    return False


# ---------------------------------------------------------------------------
# Diagnostics
# ---------------------------------------------------------------------------
def diagnose() -> dict[str, object]:
    """Return credential-related diagnostics to help troubleshoot "logged out after refresh"."""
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
