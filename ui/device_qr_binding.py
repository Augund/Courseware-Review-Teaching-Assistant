"""Phone-side QR binding page (entered via `?bind_ticket=bt_...`).

Why `st.session_state` is not used for cross-device state:
  The desktop and phone are two completely independent Streamlit sessions, with invisible in-memory state.
  Therefore **all state lives in Supabase's `device_bind_tickets` table**, and both ends simply poll it
  (`st.fragment(run_every=...)`). `st.session_state` stores only private per-session data such as
  "the phone's own ticket + claim secret" and holds no shared state.

Security boundary on the phone side:
  * The page shows only a masked Owner hint (the first 8 chars of the Owner) and the initiating device name;
  * Scanning **cannot** complete binding on its own; the desktop must approve it;
  * Claiming the Token requires the claim secret in this session (fails closed if lost on refresh, never mis-binds).
"""

from __future__ import annotations

import logging

import streamlit as st

from auth import cookie_manager
from auth.models import AuthError
from services import device_binding_service as binding
from services.device_binding_service import (
    BindingError,
    TicketPreview,
    format_remaining,
)

logger = logging.getLogger(__name__)

#: The phone session remembers "which ticket I scanned" and the claim secret (this browser session only)
CLAIM_KEY = "_qr_claim"
TOKEN_KEY = "_qr_device_token"
POLL_SECONDS = 2


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
def render_scan_page(raw_ticket: str) -> None:
    """Render the phone-side binding flow."""
    st.markdown("## 📱 Bind a new device by QR code")

    state = st.session_state.get(CLAIM_KEY) or {}
    same_ticket = state.get("raw_ticket") == raw_ticket

    try:
        preview = binding.inspect_ticket(raw_ticket)
    except BindingError as exc:
        st.error(str(exc))
        st.caption("Go back to the desktop and click 'Bind a new device by QR code' again to generate a new QR code.")
        _render_manual_fallback()
        return

    if not same_ticket:
        _render_confirm_form(preview)
        return

    # This session has already submitted the request: enter the waiting / claim stage
    _render_waiting(raw_ticket, preview, claim_secret=state.get("claim_secret") or "")


# ---------------------------------------------------------------------------
# Step 1: confirm
# ---------------------------------------------------------------------------
def _render_confirm_form(preview: TicketPreview) -> None:
    with st.container(border=True):
        st.markdown(f"**Binding to:** {preview.owner_hint}")
        if preview.initiator_device_name:
            st.caption(f"Initiating device: {preview.initiator_device_name}")
        st.caption(f"Link valid for: {format_remaining(preview.remaining_seconds)}")

    st.info(
        "To confirm this is really you, binding must be **approved on the desktop**.\n\n"
        "After clicking the button below, go back to the desktop to see the request and click 'Approve'."
    )

    if not preview.usable:
        st.warning("This binding link has been used or has expired. Please generate a new QR code on the desktop.")
        return

    with st.form("qr_bind_confirm"):
        device_name = st.text_input(
            "Name of this device",
            value=_guess_device_name(),
            max_chars=100,
            help="For example My Phone, to identify it in Device Management later.",
        )
        submitted = st.form_submit_button(
            "✅ Bind this device", type="primary", use_container_width=True
        )

    if not submitted:
        return

    try:
        result = binding.submit_request(
            preview.raw_ticket, device_name, user_agent=_user_agent()
        )
    except BindingError as exc:
        st.error(str(exc))
        return
    except Exception as exc:  # noqa: BLE001
        logger.exception("Failed to submit the binding request")
        st.error(f"Submission failed: {exc}")
        return

    # The claim secret exists only in this browser session; fails closed if lost on refresh
    st.session_state[CLAIM_KEY] = {
        "raw_ticket": result.raw_ticket,
        "claim_secret": result.claim_secret,
        "ticket_id": result.ticket_id,
    }
    st.rerun()


# ---------------------------------------------------------------------------
# Step 2: wait for desktop approval → claim the Token
# ---------------------------------------------------------------------------
def _render_waiting(raw_ticket: str, preview: TicketPreview, *, claim_secret: str) -> None:
    with st.container(border=True):
        st.markdown(f"**Bound Owner:** {preview.owner_hint or '(Confirmed)'}")
        if preview.requested_device_name:
            st.caption(f"This device will be registered as: {preview.requested_device_name}")

    if not claim_secret:
        st.warning(
            "This phone's request credential was lost (possibly because the page was refreshed or the browser changed).\n\n"
            "Please cancel this binding on the desktop, then scan again."
        )
        _render_cancel_button(raw_ticket)
        return

    # Poll: only refresh while "waiting", to avoid wasting requests
    _poll_status(raw_ticket)


def _poll_status(raw_ticket: str) -> None:
    """Read the ticket status every 2 seconds (all state comes from the database)."""
    try:
        from streamlit import fragment
    except Exception:  # noqa: BLE001 - old Streamlit versions have no fragment
        fragment = None

    if fragment is not None:
        poller = fragment(run_every=POLL_SECONDS)(_render_status_once)
    else:
        poller = _render_status_once
    poller(raw_ticket)


def _render_status_once(raw_ticket: str) -> None:
    try:
        status = binding.request_status(raw_ticket)
    except BindingError as exc:
        st.error(str(exc))
        return
    except Exception as exc:  # noqa: BLE001
        st.warning(f"Unable to get the status right now; will retry automatically. ({exc})")
        return

    state = status.get("state")
    remaining = format_remaining(status.get("remaining_seconds") or 0)

    if state in ("pending", "requested"):
        st.info(f"⏳ Waiting for desktop approval… (link {remaining} remaining)")
        st.caption("Go back to the desktop's 'Device management → Bind a new device by QR code' and click 'Approve'.")
        _render_cancel_button(raw_ticket)
        return

    if state == "approved":
        _claim_and_finish(raw_ticket)
        return

    if state == "consumed":
        st.error("This binding link has already been used. If the phone did not sign in automatically, please scan again.")
        _reset()
        return

    if state == "expired":
        st.error("The QR code has expired. Please generate a new one on the desktop.")
        _reset()
        return

    st.error("This binding was cancelled or rejected.")
    _reset()


def _claim_and_finish(raw_ticket: str) -> None:
    """The desktop approved: one-time claim of the new device Token and write it to the Cookie."""
    state = st.session_state.get(CLAIM_KEY) or {}
    claim_secret = state.get("claim_secret") or ""
    existing = st.session_state.get(TOKEN_KEY)

    if not existing:
        try:
            result = binding.claim(raw_ticket, claim_secret)
        except BindingError as exc:
            st.error(str(exc))
            _render_cancel_button(raw_ticket)
            return
        except Exception as exc:  # noqa: BLE001
            logger.exception("Failed to claim the device credential")
            st.error(f"Failed to claim the device credential: {exc}")
            return
        existing = result.device_token
        st.session_state[TOKEN_KEY] = existing
        mode = cookie_manager.persist_token(existing)
        logger.info("QR binding complete: device=%s credential_mode=%s", result.device_id, mode)

    _cleanup_query()
    st.success("✅ Bound! Entering chat…")
    st.session_state.pop(CLAIM_KEY, None)
    st.session_state.pop(TOKEN_KEY, None)
    for key in ("_pending_device_token",):
        st.session_state.pop(key, None)

    # Make the next script run re-resolve the identity (the browser now carries the new Token)
    rerun = getattr(st, "rerun", None)
    if callable(rerun):
        try:
            rerun(scope="app")
        except TypeError:
            rerun()


# ---------------------------------------------------------------------------
# Cancel and fallback
# ---------------------------------------------------------------------------
def _render_cancel_button(raw_ticket: str) -> None:
    if st.button("Cancel this binding", key="qr_cancel", use_container_width=True):
        try:
            binding.cancel_from_phone(raw_ticket)
        except Exception as exc:  # noqa: BLE001
            st.warning(f"Cancel failed: {exc}")
        _reset()
        st.info("Cancelled. The QR code on the desktop is invalidated too and needs to be regenerated.")


def _render_manual_fallback() -> None:
    """When the scan page is invalid, tell the user what other route is available."""
    st.caption("You can also go back to this device and manually bind by entering the Owner Key on the binding page.")


def _reset() -> None:
    st.session_state.pop(CLAIM_KEY, None)
    st.session_state.pop(TOKEN_KEY, None)
    _cleanup_query()


def _cleanup_query() -> None:
    try:
        from services.device_binding_service import QUERY_PARAM

        if QUERY_PARAM in st.query_params:
            del st.query_params[QUERY_PARAM]
    except Exception:  # noqa: BLE001
        pass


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


__all__ = ["CLAIM_KEY", "TOKEN_KEY", "render_scan_page"]
