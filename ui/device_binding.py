"""Device binding page.

Exposes only one entry point: render_binding_gate()
  * Bound → returns OwnerContext
  * Unbound → renders the binding UI and returns None (the caller should st.stop())

Four states:
  0. URL has a scan ticket (?bind_ticket=bt_...) → phone scan binding page (priority)
  1. The system has no Owner yet → show the initialization panel (optional passphrase protection)
  2. An Owner exists but no device → show the Owner Key + device name binding form
  3. Bound → let through directly
"""

from __future__ import annotations

import logging

import streamlit as st

from auth import cookie_manager, device_auth, owner_manager
from auth.models import AuthError
from auth.models import OwnerContext
from config.settings import get_settings

logger = logging.getLogger(__name__)

PENDING_TOKEN_KEY = "_pending_device_token"
NEW_OWNER_KEY = "_new_owner_key"


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
def render_binding_gate() -> OwnerContext | None:
    """Return the authenticated context; when unauthenticated, render the binding UI and return None."""
    ctx = device_auth.get_current_owner()
    if ctx is not None:
        _clear_scan_query()
        return ctx

    # A link opened by phone scan: render the scan binding page first and do not show the Owner Key form
    if _render_scan_entry():
        return None

    # After writing the Cookie, read it back to verify: if the browser (e.g. Cloud's third-party context) blocked the Cookie,
    # immediately fall back to URL credential mode automatically, without the user having to click "Use link mode".
    _auto_downgrade_if_cookie_blocked()

    error = device_auth.pop_auth_error()
    if error:
        st.warning(error)

    owner = owner_manager.get_single_owner()
    if owner is None or not owner_manager.has_owner_key(owner):
        _render_initialization()
    else:
        _render_bind_form()

    _render_pending_token_fallback()
    return None


def _auto_downgrade_if_cookie_blocked() -> None:
    """When the Cookie was not written, automatically switch to a URL credential so the user is not stuck on the binding page."""
    token = st.session_state.get(PENDING_TOKEN_KEY)
    if not token:
        return
    try:
        verified = cookie_manager.cookie_is_verified()
    except Exception:  # noqa: BLE001
        verified = None

    if verified is False:
        logger.info("Cookie write did not take effect; falling back to URL credential mode automatically")
        retry = st.session_state.pop("_retry_cookie", False)
        if retry:
            # The user manually clicked "Retry Cookie" and it was still blocked: state the reason clearly instead of silently rerunning
            st.session_state["_cookie_blocked_notice"] = "retry"
        else:
            st.session_state["_cookie_blocked_notice"] = "auto"
        cookie_manager.persist_token(token, mode=cookie_manager.MODE_BOTH)
        try:
            st.rerun()
        except Exception:  # noqa: BLE001
            pass
    elif verified is True:
        # Cookie confirmed working: clear the temporarily stored plaintext Token (security)
        st.session_state.pop(PENDING_TOKEN_KEY, None)
        st.session_state.pop("_cookie_blocked_notice", None)


def _render_scan_entry() -> bool:
    """If the URL has a scan ticket, render the phone binding page and return True."""
    from services.device_binding_service import QUERY_PARAM, extract_ticket, is_reachable_by_phone

    raw = None
    try:
        raw = st.query_params.get(QUERY_PARAM)
        if isinstance(raw, list):
            raw = raw[0] if raw else None
    except Exception:  # noqa: BLE001 - outside Streamlit runtime
        return False

    if not raw:
        return False

    if extract_ticket(str(raw)) is None:
        st.error("The binding link format is invalid. Please generate a new QR code on the desktop.")
        _clear_scan_query()
        return True

    from ui.device_qr_binding import render_scan_page

    render_scan_page(str(raw))
    return True


def _clear_scan_query() -> None:
    """After binding completes, remove the ticket from the address bar to avoid leaking it into history/Referer."""
    from services.device_binding_service import QUERY_PARAM

    try:
        if QUERY_PARAM in st.query_params:
            del st.query_params[QUERY_PARAM]
    except Exception:  # noqa: BLE001
        pass


# ---------------------------------------------------------------------------
# State 1: first-time initialization
# ---------------------------------------------------------------------------
def _render_initialization() -> None:
    st.subheader("👋 First use: initialize your personal Owner")
    st.markdown(
        "The system will generate an Owner ID and an **Owner Key** that belong **only to you**.\n\n"
        "- The Owner ID is an internal identifier and cannot be used to log in.\n"
        "- The Owner Key is only needed when **binding a new device for the first time**.\n"
        "- The Key is shown only once; save it to a password manager right away."
    )

    settings = get_settings()
    bootstrap_input = ""
    if settings.auth_bootstrap_key:
        st.info("Initialization passphrase protection is enabled: creating an Owner requires AUTH_BOOTSTRAP_KEY.")
        bootstrap_input = st.text_input("Initialization passphrase", type="password")

    if st.button("Create my Owner", type="primary", use_container_width=True):
        try:
            result = owner_manager.bootstrap_owner(bootstrap_input or None)
        except AuthError as exc:
            st.error(str(exc))
            return
        except Exception as exc:  # noqa: BLE001
            st.error(f"Initialization failed: {exc}")
            return

        if result is None:
            st.info("An Owner already exists; enter the Owner Key directly to bind a device.")
            st.rerun()

        st.session_state[NEW_OWNER_KEY] = result["owner_key"]
        st.rerun()

    _render_new_owner_key()


def _render_new_owner_key() -> None:
    key = st.session_state.get(NEW_OWNER_KEY)
    if not key:
        return

    st.success("Owner created! Here is your Owner Key (shown this once only):")
    st.code(key, language=None)
    st.warning(
        "⚠️ Copy and save it right away. Once the page is closed it can never be viewed again; "
        "if lost, it can only be regenerated from an already-bound device."
    )


# ---------------------------------------------------------------------------
# State 2: bind a device
# ---------------------------------------------------------------------------
def _render_bind_form() -> None:
    st.subheader("🔗 Bind this device")

    new_key = st.session_state.get(NEW_OWNER_KEY)
    if new_key:
        st.caption("The newly generated Owner Key has been filled in automatically; enter a device name to complete binding.")

    with st.form("bind_device_form"):
        owner_key = st.text_input(
            "Owner Key",
            value=new_key or "",
            type="password",
            placeholder="ok_...",
            help="Generated on any already-bound device; used only to bind a new device.",
        )
        device_name = st.text_input(
            "Device name",
            value=_guess_device_name(),
            max_chars=100,
            help="For example My Laptop / My Phone, to tell devices apart in Device Management later.",
        )
        submitted = st.form_submit_button("Bind", type="primary", use_container_width=True)

    if not submitted:
        return

    try:
        result = device_auth.bind_device(
            owner_key,
            device_name,
            user_agent=_user_agent(),
        )
    except AuthError as exc:
        st.error(str(exc))
        return
    except Exception as exc:  # noqa: BLE001
        logger.exception("Device binding failed")
        st.error(f"Binding failed: {exc}")
        return

    # Stored only temporarily in server-side session_state, as a fallback when the Cookie fails
    st.session_state[PENDING_TOKEN_KEY] = result.device_token
    # Key point: Streamlit Cloud apps are often embedded in cross-site iframes, and Chrome blocks
    # third-party Cookies, so `document.cookie` writes fail silently. To avoid leaving the user stuck on the binding page,
    # after a successful bind write both the Cookie and the URL parameter (link mode) so this redirect enters the app;
    # if the next request finds the Cookie really took effect, it automatically clears the Token from the address bar.
    mode = cookie_manager.persist_token(result.device_token, mode=cookie_manager.MODE_BOTH)
    st.session_state.pop(NEW_OWNER_KEY, None)

    # The UI will not show this result again in this rerun (it immediately reruns into the app);
    # whether the Cookie was really accepted is determined on the next request by cookie_is_verified().
    st.success(f"Bound: {result.device_name}")
    if mode == cookie_manager.MODE_BOTH:
        st.caption("If the browser does not support Cookies, the link credential in the address bar will be used automatically.")
    st.rerun()


# ---------------------------------------------------------------------------
# Fallback: Cookie was not accepted
# ---------------------------------------------------------------------------
def _render_pending_token_fallback() -> None:
    token = st.session_state.get(PENDING_TOKEN_KEY)
    if not token:
        return

    st.divider()
    notice = st.session_state.pop("_cookie_blocked_notice", None)
    if notice == "retry":
        st.warning(
            "⚠️ The browser still rejected the Cookie after retrying. This is usually because the Streamlit Cloud page "
            "runs in a cross-site iframe, and Chrome blocks third-party Cookies and storage.\n\n"
            "A credential has been placed in the current address bar (link mode) and stays valid on refresh; "
            "do not click 'Retry Cookie' again — just enter the app."
        )
    elif notice:
        st.warning(
            "⚠️ The browser did not save the login Cookie (common cause: the Streamlit Cloud page "
            "runs in a cross-site iframe, and Chrome blocks third-party Cookies).\n\n"
            "The system has automatically switched to link mode; the credential is in the current address bar and stays valid on refresh. "
            "If you copy the URL, do not share it with others."
        )
    else:
        st.warning(
            "Bound, but the browser seems not to have accepted the Cookie (private mode or iframe restrictions).\n"
            "You can switch to 'link mode': the device credential is placed in a URL parameter and stays valid on refresh, "
            "but it appears in browser history, so it is less secure than a Cookie."
        )
    col1, col2 = st.columns(2)
    if col1.button("Use link mode", use_container_width=True):
        cookie_manager.persist_token(token, mode=cookie_manager.MODE_BOTH)
        st.rerun()
    if col2.button("Retry Cookie", use_container_width=True):
        cookie_manager.persist_token(token, mode=cookie_manager.MODE_COOKIE)
        # The previous "write → read back" result is recorded here: if it never took effect, tell the user clearly
        st.session_state["_retry_cookie"] = True
        st.rerun()


# ---------------------------------------------------------------------------
# Utilities
# ---------------------------------------------------------------------------
def _user_agent() -> str | None:
    try:
        return st.context.headers.get("User-Agent")
    except Exception:  # noqa: BLE001
        return None


def _guess_device_name() -> str:
    ua = (_user_agent() or "").lower()
    if not ua:
        return "My device"
    if "iphone" in ua:
        return "iPhone"
    if "ipad" in ua:
        return "iPad"
    if "android" in ua:
        return "Android phone"
    if "windows" in ua:
        return "Windows PC"
    if "macintosh" in ua or "mac os" in ua:
        return "Mac"
    if "linux" in ua:
        return "Linux device"
    return "My device"


__all__ = ["render_binding_gate", "NEW_OWNER_KEY", "PENDING_TOKEN_KEY"]
