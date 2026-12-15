"""Device binding and identity resolution.

Core principles:
  * owner_id is resolved only server-side from the device Token and is never accepted from the front end.
  * Binding a new device must provide the Owner Key; afterwards, day-to-day access uses only the device Token.
  * Revocation takes effect immediately (revoked_at is checked on every request); other devices are unaffected.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from auth import cookie_manager
from auth.models import (
    AuthError,
    AuthRequiredError,
    BindResult,
    DeviceRevokedError,
    InvalidDeviceTokenError,
    InvalidOwnerKeyError,
    OwnerContext,
)
from auth.owner_manager import rotate_owner_key, verify_owner_key
from auth.tokens import (
    generate_device_token,
    hash_token,
    looks_like_device_token,
    looks_like_owner_key,
    mask_secret,
)
from database import device_repository as devices
from database.supabase_client import ConflictError, ValidationError

logger = logging.getLogger(__name__)

#: Minimum interval between device last-seen updates (avoids writing to the DB on every rerun)
LAST_SEEN_THROTTLE = timedelta(minutes=2)


# ---------------------------------------------------------------------------
# Binding
# ---------------------------------------------------------------------------
def bind_device(
    owner_key: str,
    device_name: str,
    *,
    user_agent: str | None = None,
) -> BindResult:
    """Bind a new device using the Owner Key.

    The device_token returned on success appears only this once; the caller must write it to the browser credential immediately.
    """
    key = (owner_key or "").strip()
    if not key:
        raise InvalidOwnerKeyError("Please enter the Owner Key")
    if not looks_like_owner_key(key):
        # A bad format yields the same error, avoiding leaking "what makes a Key valid"
        raise InvalidOwnerKeyError("The Owner Key is incorrect")

    device_name = (device_name or "").strip()
    if not device_name:
        raise ValidationError("Please enter a device name")
    if len(device_name) > devices.DEVICE_NAME_MAX:
        raise ValidationError(f"The device name cannot exceed {devices.DEVICE_NAME_MAX} characters")

    owner = verify_owner_key(key)
    if owner is None:
        logger.warning("Binding failed: Owner Key mismatch (%s)", mask_secret(key))
        raise InvalidOwnerKeyError("The Owner Key is incorrect")

    token = generate_device_token()
    token_hash = hash_token(token)

    try:
        device = devices.create_device(
            owner_id=owner["owner_id"],
            device_name=device_name,
            token_hash=token_hash,
            user_agent=user_agent,
        )
    except ConflictError:
        # A collision of 256-bit random strings is negligible, but retrying once is safer
        token = generate_device_token()
        device = devices.create_device(
            owner_id=owner["owner_id"],
            device_name=device_name,
            token_hash=hash_token(token),
            user_agent=user_agent,
        )

    logger.info(
        "Device bound: owner=%s device=%s name=%r token=%s",
        owner["owner_id"],
        device["id"],
        device_name,
        mask_secret(token),
    )
    return BindResult(
        owner_id=owner["owner_id"],
        device_id=device["id"],
        device_name=device_name,
        device_token=token,
    )


# ---------------------------------------------------------------------------
# Verification
# ---------------------------------------------------------------------------
def verify_device(device_token: str, *, touch: bool = True) -> OwnerContext:
    """Verify the device Token and return the auth context.

    Raises on failure (rather than returning None) so callers can distinguish
    "no Token", "invalid Token", and "device revoked".
    """
    token = (device_token or "").strip()
    if not token or not looks_like_device_token(token):
        raise InvalidDeviceTokenError("The device credential format is invalid")

    row = devices.get_device_by_token_hash(hash_token(token))
    if row is None:
        raise InvalidDeviceTokenError("The device credential is invalid")

    if row.get("revoked_at"):
        logger.info("Revoked device attempted access: %s", row.get("id"))
        raise DeviceRevokedError("This device has been revoked; please re-bind with the Owner Key")

    if touch and _should_touch(row.get("last_seen_at")):
        try:
            devices.update_last_seen(row["id"])
        except Exception as exc:  # noqa: BLE001 - a failed activity update must not block access
            logger.warning("Failed to update last_seen_at: %s", exc)

    return OwnerContext(
        owner_id=row["owner_id"],
        device_id=row["id"],
        device_name=row.get("device_name"),
    )


def _should_touch(last_seen_at: Any) -> bool:
    """Only write to the DB when more than the threshold has passed since the last record."""
    if not last_seen_at:
        return True
    try:
        if isinstance(last_seen_at, datetime):
            previous = last_seen_at
        else:
            text = str(last_seen_at).replace("Z", "+00:00")
            previous = datetime.fromisoformat(text)
        if previous.tzinfo is None:
            previous = previous.replace(tzinfo=timezone.utc)
    except (ValueError, TypeError):
        return True
    return datetime.now(timezone.utc) - previous > LAST_SEEN_THROTTLE


# ---------------------------------------------------------------------------
# Current identity
# ---------------------------------------------------------------------------
def get_current_owner() -> OwnerContext | None:
    """Resolve the current identity from the browser credential; returns None if unbound/revoked.

    Note: this function runs on every script execution, so it does not cache across users,
    avoiding users of a streaming app getting each other's identity.
    """
    token, source = cookie_manager.read_token_with_source()
    if not token:
        return None
    try:
        ctx = verify_device(token)
    except AuthError as exc:
        _remember_auth_error(str(exc))
        return None

    # If this request came in via the URL parameter but the Cookie is actually already set (e.g. switched browsers,
    # or the user sent themselves the link), remove the Token from the address bar to reduce exposure.
    if source == "query" and cookie_manager.cookie_present():
        cookie_manager.remove_query_token()
    return ctx


def require_owner() -> OwnerContext:
    """Require authentication; raises AuthRequiredError otherwise."""
    ctx = get_current_owner()
    if ctx is None:
        raise AuthRequiredError("The current device is not bound; please enter the Owner Key first")
    return ctx


def _remember_auth_error(message: str) -> None:
    """Temporarily store the failure reason in session_state for the UI (does not affect security)."""
    try:
        import streamlit as st

        st.session_state["auth_error"] = message
    except Exception:  # noqa: BLE001 - ignore outside Streamlit
        pass


def pop_auth_error() -> str | None:
    """Take and clear the last authentication error message."""
    try:
        import streamlit as st

        return st.session_state.pop("auth_error", None)
    except Exception:  # noqa: BLE001
        return None


# ---------------------------------------------------------------------------
# Device management
# ---------------------------------------------------------------------------
def get_bound_devices(ctx: OwnerContext, *, include_revoked: bool = True) -> list[dict[str, Any]]:
    """List the current Owner's devices (Token hashes are stripped)."""
    _ensure_authenticated(ctx)
    rows = devices.list_devices(ctx.owner_id, include_revoked=include_revoked)
    return [devices.public_device_view(row) for row in rows]


def revoke_device(ctx: OwnerContext, device_id: str) -> dict[str, Any]:
    """Revoke the given device. Its Token becomes invalid immediately."""
    _ensure_authenticated(ctx)
    row = devices.revoke_device(device_id, ctx.owner_id)
    logger.info("Device revoked: owner=%s device=%s", ctx.owner_id, device_id)
    _cancel_bind_tickets(ctx.owner_id, device_id)
    return devices.public_device_view(row)


def _cancel_bind_tickets(owner_id: str, device_id: str) -> None:
    """When revoking a device, also invalidate the QR binding tickets it initiated.

    Failures are only logged: a ticket cleanup failure must not make "revoke device" look like it did not take effect.
    """
    try:
        from services.device_binding_service import on_device_revoked

        on_device_revoked(owner_id, device_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Failed to invalidate the device's QR binding tickets: %s", exc)


def unbind_current_device(ctx: OwnerContext) -> bool:
    """Actively unbind the current device (equivalent to logging out)."""
    _ensure_authenticated(ctx)
    if not ctx.device_id:
        return False
    devices.revoke_device(ctx.device_id, ctx.owner_id)
    _cancel_bind_tickets(ctx.owner_id, ctx.device_id)
    cookie_manager.clear_token()
    return True


def regenerate_owner_key(ctx: OwnerContext) -> str:
    """Regenerate the Owner Key (protected: must be initiated by an authenticated device)."""
    _ensure_authenticated(ctx)
    new_key = rotate_owner_key(ctx.owner_id)
    logger.info("Owner Key rotation triggered by device %s", ctx.device_id)
    return new_key


def _ensure_authenticated(ctx: OwnerContext | None) -> None:
    if ctx is None or not ctx.authenticated:
        raise AuthRequiredError("A verified device identity is required")


def get_device_detail(ctx: OwnerContext, device_id: str) -> dict[str, Any] | None:
    """View a single device (with ownership check)."""
    _ensure_authenticated(ctx)
    row = devices.get_device(device_id, ctx.owner_id)
    return devices.public_device_view(row) if row else None


__all__ = [
    "LAST_SEEN_THROTTLE",
    "bind_device",
    "get_bound_devices",
    "get_current_owner",
    "get_device_detail",
    "pop_auth_error",
    "regenerate_owner_key",
    "require_owner",
    "revoke_device",
    "unbind_current_device",
    "verify_device",
]
