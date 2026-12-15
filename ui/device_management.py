"""Device management page: view / revoke devices, regenerate the Owner Key, unbind the current device.

Security points:
  * All operations are based on OwnerContext (resolved server-side from the Token); no owner_id is accepted from the front end.
  * After revocation the device's Token becomes invalid immediately; other devices are unaffected.
  * A new Owner Key is shown only once; the old Key becomes invalid immediately.
"""

from __future__ import annotations

import logging

import streamlit as st

from auth import device_auth
from auth.models import AuthError, OwnerContext
from auth.tokens import mask_secret

logger = logging.getLogger(__name__)

_CONFIRM_REVOKE = "_confirm_revoke_device"
_NEW_KEY = "_rotated_owner_key"
_ACTIVE_TICKET = "_active_bind_ticket"


def render_device_management(ctx: OwnerContext) -> None:
    """Render the device management panel."""
    st.subheader("🖥️ Device management")

    col1, col2 = st.columns([3, 2])
    with col1:
        st.caption("Owner ID (internal identifier; cannot be used as a credential)")
        st.code(ctx.owner_id, language=None)
    with col2:
        st.caption("Current device")
        st.info(f"{ctx.device_name or 'Unnamed'}")

    _render_rotated_key()

    _render_qr_binding(ctx)

    devices = _load_devices(ctx)
    if devices is None:
        return

    st.markdown("### Bound devices")
    for device in devices:
        _render_device_row(ctx, device)

    st.divider()
    _render_key_rotation(ctx)
    _render_unbind_current(ctx)


# ---------------------------------------------------------------------------
# QR-code binding of a new device
# ---------------------------------------------------------------------------
def _render_qr_binding(ctx: OwnerContext) -> None:
    """Generate QR code → wait for the phone request → approve/reject → show the result.

    All state comes from the database, so refreshing the page or switching tabs loses nothing.
    """
    from services import device_binding_service as binding
    from services import qr_service

    st.markdown("### 📱 Bind a new device by QR code")
    st.caption(
        "Have the phone scan the code to open the binding page; after the phone submits a request, **approve it here**, "
        "and the phone gets its own device credential sharing this Owner's data."
    )

    ticket = st.session_state.get(_ACTIVE_TICKET)
    if ticket:
        _render_active_ticket(ctx, binding, qr_service, ticket)
        return

    if st.button("Generate QR code", key="start_qr_binding", use_container_width=True):
        try:
            handle = binding.request_ticket(ctx)
        except binding.BindingError as exc:
            st.error(str(exc))
            return
        except Exception as exc:  # noqa: BLE001
            logger.exception("Failed to generate a scan ticket")
            st.error(f"Generation failed: {exc}")
            return
        st.session_state[_ACTIVE_TICKET] = {
            "ticket_id": handle.ticket_id,
            "url": handle.url,
            "raw_ticket": handle.raw_ticket,
            "url_source": handle.url_source,
        }
        st.rerun()


def _render_active_ticket(ctx: OwnerContext, binding, qr_service, ticket: dict) -> None:
    """Render the "QR code generated" area and poll its status."""
    url = ticket.get("url") or ""
    source = ticket.get("url_source") or ""

    # Address-source hint: a successful auto-inference only shows a light notice, no error
    if source == "detected-lan":
        st.caption("Automatically using this machine's LAN address; make sure the phone and computer are on the same Wi-Fi.")
    elif source == "loopback-only":
        st.warning(
            "The auto-detected address is localhost, and no LAN IP was detected.\n\n"
            "Please open this site with `http://<computer LAN IP>:8501` first and then generate the QR code, "
            "or send the link below directly to the phone."
        )
    elif source == "none":
        st.warning(
            "The current session cannot obtain a reachable application address.\n\n"
            "Please access this site through an `http(s)://` address (not a local file or proxy), "
            "or open the link below directly in the phone browser."
        )

    # Show the link in a code block: avoids Markdown parsing _ / - in the ticket as formatting
    st.caption("The phone can also open this link directly:")
    st.code(url, language=None)

    if not binding.is_reachable_by_phone(url) and source not in ("loopback-only", "none"):
        st.warning("The current link points to a local address that the phone cannot reach.")

    qr = qr_service.render_qr(url)
    if qr.available:
        st.image(qr.png_bytes, caption="Scan with your phone camera", width=220)
    else:
        st.info(f"Cannot generate a QR code image ({qr.reason}); please open the link above on your phone.")
    st.caption("⚠️ The link is equivalent to a one-time binding request; do not forward it. It expires automatically.")

    try:
        from streamlit import fragment
    except Exception:  # noqa: BLE001
        fragment = None

    if fragment is not None:
        panel = fragment(run_every=2)(_render_ticket_status)
    else:
        panel = _render_ticket_status
    panel(ctx, binding, ticket)


def _render_ticket_status(ctx: OwnerContext, binding, ticket: dict) -> None:
    """Poll the ticket status and render the matching buttons (desktop side)."""
    ticket_id = ticket.get("ticket_id") or ""
    try:
        view = binding.status(ctx, ticket_id)
    except Exception as exc:  # noqa: BLE001
        st.warning(f"Unable to get the binding status right now: {exc}")
        return

    if view is None:
        st.error("The binding request was lost. Please generate a new QR code.")
        _clear_active_ticket()
        return

    state = view.get("state")
    remaining = binding.format_remaining(view.get("remaining_seconds") or 0)

    if state == "pending":
        st.info(f"⏳ Waiting for the phone to scan… ({remaining} remaining)")
        _render_cancel_ticket(ctx)
        return

    if state == "requested":
        st.warning("📲 A new device requests to bind. Please confirm this is you:")
        with st.container(border=True):
            st.markdown(f"**Device name:** {view.get('device_name') or '(Unnamed)'}")
            ua = view.get("user_agent") or ""
            if ua:
                st.caption(f"User-Agent: {ua[:120]}")
            st.caption(f"Link valid for: {remaining}")

        col1, col2 = st.columns(2)
        if col1.button("✅ Approve", key="approve_bind", type="primary", use_container_width=True):
            _approve(ctx, binding, ticket_id)
        if col2.button("❌ Reject", key="reject_bind", use_container_width=True):
            _reject(ctx, binding, ticket_id)
        return

    if state == "approved":
        st.success(f"✅ Approved; waiting for the phone to claim its device credential… ({remaining} remaining)")
        with st.container(border=True):
            st.markdown(f"**Device name:** {view.get('device_name') or '(Unnamed)'}")
        col1, col2 = st.columns(2)
        if col1.button("Revert this approval", key="revert_approve", use_container_width=True):
            _reject(ctx, binding, ticket_id)
        if col2.button("Finish", key="close_ticket", use_container_width=True):
            _clear_active_ticket()
            st.rerun()
        return

    if state == "consumed":
        st.success(
            f"🎉 Bound: {view.get('device_name') or 'New device'} has joined. "
            "It has its own device credential and can be revoked at any time from the device list below."
        )
        if st.button("Done", key="finish_bind", type="primary", use_container_width=True):
            _clear_active_ticket()
            st.rerun()
        return

    if state == "expired":
        st.error("The QR code has expired. Please generate a new one.")
    elif state == "cancelled":
        st.warning("This binding was cancelled or rejected.")
    else:
        st.warning(f"Unknown state: {state}")

    if st.button("Generate a new QR code", key="regen_bind"):
        _clear_active_ticket()
        st.rerun()


def _render_cancel_ticket(ctx: OwnerContext) -> None:
    if st.button("Cancel this binding", key="cancel_ticket", use_container_width=True):
        _cancel(ctx)


def _approve(ctx: OwnerContext, binding, ticket_id: str) -> None:
    try:
        binding.approve(ctx, ticket_id)
    except Exception as exc:  # noqa: BLE001
        st.error(f"Approval failed: {exc}")
        return
    st.rerun()


def _reject(ctx: OwnerContext, binding, ticket_id: str) -> None:
    try:
        binding.reject(ctx, ticket_id)
    except Exception as exc:  # noqa: BLE001
        st.error(f"Operation failed: {exc}")
        return
    st.rerun()


def _cancel(ctx: OwnerContext) -> None:
    from services import device_binding_service as binding

    ticket = st.session_state.get(_ACTIVE_TICKET) or {}
    try:
        if ticket.get("ticket_id"):
            binding.cancel(ctx, ticket["ticket_id"])
    except Exception as exc:  # noqa: BLE001
        st.warning(f"Cancel failed: {exc}")
    _clear_active_ticket()
    st.rerun()


def _clear_active_ticket() -> None:
    st.session_state.pop(_ACTIVE_TICKET, None)


# ---------------------------------------------------------------------------
# Device list
# ---------------------------------------------------------------------------
def _load_devices(ctx: OwnerContext) -> list[dict] | None:
    try:
        return device_auth.get_bound_devices(ctx)
    except AuthError as exc:
        st.error(str(exc))
        return None
    except Exception as exc:  # noqa: BLE001
        logger.exception("Failed to load the device list")
        st.error(f"Failed to load the device list: {exc}")
        return None


def _render_device_row(ctx: OwnerContext, device: dict) -> None:
    is_current = device["id"] == ctx.device_id
    active = device["is_active"]

    label = device["device_name"] or "Unnamed device"
    if is_current:
        label += " (current device)"
    if not active:
        label += " · Revoked"

    with st.container(border=True):
        left, right = st.columns([4, 1])
        with left:
            st.markdown(f"**{label}**")
            st.caption(
                f"Bound {_fmt(device.get('created_at'))} · "
                f"Last seen {_fmt(device.get('last_seen_at'))}"
            )
            ua = device.get("user_agent")
            if ua:
                st.caption(f"UA: {ua[:120]}")

        with right:
            if not active:
                st.caption("—")
                return

            if st.session_state.get(_CONFIRM_REVOKE) == device["id"]:
                st.warning("Revoke this device?")
                if st.button("Confirm", key=f"confirm_{device['id']}", type="primary"):
                    _do_revoke(ctx, device)
                if st.button("Cancel", key=f"cancel_{device['id']}"):
                    st.session_state.pop(_CONFIRM_REVOKE, None)
                    st.rerun()
            else:
                if st.button("Revoke", key=f"revoke_{device['id']}"):
                    st.session_state[_CONFIRM_REVOKE] = device["id"]
                    st.rerun()


def _do_revoke(ctx: OwnerContext, device: dict) -> None:
    try:
        device_auth.revoke_device(ctx, device["id"])
    except AuthError as exc:
        st.error(str(exc))
        return
    except Exception as exc:  # noqa: BLE001
        logger.exception("Failed to revoke the device")
        st.error(f"Revoke failed: {exc}")
        return

    st.session_state.pop(_CONFIRM_REVOKE, None)
    st.success(f"Revoked '{device['device_name']}'; this device loses access immediately.")

    if device["id"] == ctx.device_id:
        # Revoking the current device: clear the local credential and reload, returning to the binding page
        st.info("You revoked the current device; signing out…")
        _clear_and_reload()


# ---------------------------------------------------------------------------
# Owner Key rotation
# ---------------------------------------------------------------------------
def _render_key_rotation(ctx: OwnerContext) -> None:
    st.markdown("### Owner Key")
    st.caption(
        "The Key is only used to bind new devices. After regenerating, the old Key becomes invalid immediately; "
        "already-bound devices are unaffected."
    )

    with st.expander("Regenerate Owner Key", expanded=False):
        st.warning(
            "After generating a new Key, any device still using the old Key can no longer bind. "
            "Please save the new Key to a password manager."
        )
        confirm = st.checkbox("I understand the old Key becomes invalid immediately", key="confirm_rotate")
        if st.button("Generate a new Owner Key", disabled=not confirm):
            try:
                new_key = device_auth.regenerate_owner_key(ctx)
            except AuthError as exc:
                st.error(str(exc))
                return
            except Exception as exc:  # noqa: BLE001
                logger.exception("Owner Key rotation failed")
                st.error(f"Generation failed: {exc}")
                return
            st.session_state[_NEW_KEY] = new_key
            st.rerun()


def _render_rotated_key() -> None:
    key = st.session_state.pop(_NEW_KEY, None)
    if not key:
        return
    st.success("A new Owner Key has been generated (shown this once only):")
    st.code(key, language=None)
    st.caption(f"Fingerprint: {mask_secret(key)}")
    st.warning("Save it right away. Once the page is closed it cannot be viewed again.")


# ---------------------------------------------------------------------------
# Unbind the current device
# ---------------------------------------------------------------------------
def _render_unbind_current(ctx: OwnerContext) -> None:
    with st.expander("Unbind this device", expanded=False):
        st.caption(
            "After unbinding, this device must re-enter the Owner Key to access. "
            "Other devices on phones or computers are unaffected."
        )
        if st.button("Unbind and sign out", key="unbind_current"):
            try:
                device_auth.unbind_current_device(ctx)
            except AuthError as exc:
                st.error(str(exc))
                return
            except Exception as exc:  # noqa: BLE001
                logger.exception("Failed to unbind the current device")
                st.error(f"Unbind failed: {exc}")
                return
            _clear_and_reload()


def _clear_and_reload() -> None:
    for key in ("_pending_device_token", "_confirm_revoke_device"):
        st.session_state.pop(key, None)
    st.rerun()


def _fmt(value: object) -> str:
    """Compact an ISO timestamp into a readable form."""
    if not value:
        return "—"
    text = str(value).replace("T", " ").replace("+00:00", " UTC")
    return text[:19] + (" UTC" if "UTC" in text else "")


__all__ = ["render_device_management"]
