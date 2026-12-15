"""Business layer for QR-code device binding.

Complete flow (the desktop and phone are two independent Streamlit sessions):

  Desktop (authenticated device)          Phone (unbound)
  --------------------------------      ------------------------------
  1. request_ticket()  → QR code / link
  2. Poll status()
                                        3. Scan the link → inspect_ticket()
                                        4. submit_request() → state requested
                                                (phone gets claim_secret)
  5. approve()  → state approved
                                        6. claim() → new Device Token → bound
  7. Poll status() → consumed

Security points:
  * The QR code (link) contains only a one-time ticket, **never** the Owner Key / Device Token;
  * The ticket expires in 5 minutes and can be used only once;
  * A QR code alone cannot complete binding: the desktop that initiated binding must approve it;
  * After approval, actually claiming the Token also requires the claim secret that exists only in the
    phone browser session;
  * Each new device gets an **independent** Device Token, unrelated to the desktop's Token;
  * Binding can be cancelled/reverted at any time, and revoking a device invalidates the tickets it initiated.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlencode, urlsplit

from auth import device_auth
from auth.guards import ensure_authenticated
from auth.models import AuthRequiredError, BindResult, OwnerContext, PermissionDeniedError
from auth.tokens import (
    generate_bind_claim,
    generate_bind_ticket,
    generate_device_token,
    hash_token,
    looks_like_bind_claim,
    looks_like_bind_ticket,
)
from config.settings import get_settings
from database import device_binding_repository as tickets
from database import device_repository
from database.supabase_client import ValidationError

logger = logging.getLogger(__name__)

#: Query parameter name (the phone opens a link like ?bind_ticket=bt_xxx)
QUERY_PARAM = "bind_ticket"

#: User-visible error messages (avoid leaking internal details, and avoid hinting whether a ticket exists)
MSG_INVALID = "The binding link is invalid or has expired. Please generate a new QR code on the desktop."
MSG_EXHAUSTED = "Too many binding requests. Please try again later or cancel an old QR code on the desktop first."


class BindingError(RuntimeError):
    """QR-code binding failed (safe to show to the user)."""


@dataclass(frozen=True)
class TicketHandle:
    """What the desktop gets after creating a ticket. raw_ticket is used only to build the QR code."""

    ticket_id: str
    raw_ticket: str
    url: str
    expires_at: Any
    ttl_seconds: int
    #: Source of the link's base address: explicit / config / detected / detected-lan / none
    url_source: str = "explicit"

    def remaining_seconds(self, *, now: datetime | None = None) -> int:
        return remaining_seconds(self.expires_at, now=now)


# ---------------------------------------------------------------------------
# QR link address (auto-inferred, no manual APP_BASE_URL configuration needed)
# ---------------------------------------------------------------------------
#: Address characteristics that a phone / other device cannot open
_LOCAL_HOSTS = ("localhost", "127.0.0.1", "0.0.0.0", "[::1]", "::1")
#: Non-public but LAN-reachable address prefixes (RFC1918 / link-local)
_PRIVATE_PREFIXES = (
    "10.",
    "192.168.",
    "172.16.", "172.17.", "172.18.", "172.19.",
    "172.20.", "172.21.", "172.22.", "172.23.",
    "172.24.", "172.25.", "172.26.", "172.27.",
    "172.28.", "172.29.", "172.30.", "172.31.",
    "169.254.",
)


def _split_host(url: str) -> str | None:
    """Extract the URL's host (without port)."""
    try:
        parsed = urlsplit(url)
    except Exception:  # noqa: BLE001
        return None
    return (parsed.hostname or "").lower() or None


def is_local_host(host: str | None) -> bool:
    """Whether the host is a "this machine only" address such as localhost / 127.0.0.1 / 0.0.0.0."""
    value = (host or "").strip().lower()
    if not value:
        return True
    if value in _LOCAL_HOSTS:
        return True
    return value.startswith("127.")


def is_private_host(host: str | None) -> bool:
    """Whether the host is a LAN address (usually reachable from a phone, not from the internet)."""
    value = (host or "").strip().lower()
    return any(value.startswith(prefix) for prefix in _PRIVATE_PREFIXES)


def browser_base_url() -> str | None:
    """Get the application address (scheme + host + path) from the current browser request.

    Streamlit ≥ 1.37 provides `st.context.url`, which is the address in the user's browser bar,
    so Cloud deployments and LAN access both get the right domain **without manual configuration**.
    Returns None outside Streamlit or on old versions.
    """
    try:
        import streamlit as st

        url = st.context.url
    except Exception:  # noqa: BLE001
        return None

    value = (url or "").strip()
    if not value.startswith("http"):
        return None

    try:
        parsed = urlsplit(value)
    except Exception:  # noqa: BLE001
        return None
    if not parsed.scheme or not parsed.netloc:
        return None

    base = f"{parsed.scheme}://{parsed.netloc}{parsed.path or '/'}"
    return base.rstrip("/") or None


def detect_lan_ip() -> str | None:
    """Detect this machine's LAN IP (UDP connect only selects a route and sends no packets)."""
    import socket

    sock = None
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.settimeout(0.3)
        sock.connect(("8.8.8.8", 80))
        candidate = sock.getsockname()[0]
        if candidate and not is_local_host(candidate):
            return candidate
    except Exception:  # noqa: BLE001 - fall back to enumeration when offline
        pass
    finally:
        try:
            if sock is not None:
                sock.close()
        except Exception:  # noqa: BLE001
            pass

    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            candidate = info[4][0]
            if is_private_host(candidate) and not is_local_host(candidate):
                return candidate
    except Exception:  # noqa: BLE001
        return None
    return None


def resolve_base_url(explicit: str | None = None) -> tuple[str | None, str]:
    """Determine the QR link's base address by priority and return `(base_url, source)`.

    1. Passed explicitly by the caller (tests / special cases)
    2. `APP_BASE_URL` in Secrets (still supported, but **no longer required**)
    3. The current browser address `st.context.url` (correct for both Cloud and LAN access)
    4. If step 3 is localhost → replace it with the server-detected LAN IP

    A `base_url` of None means it truly cannot be determined (e.g. a command-line environment).
    """
    base = (explicit or "").strip()
    if base:
        return base.rstrip("/"), "explicit"

    configured = (get_settings().app_base_url or "").strip()
    if configured:
        return configured.rstrip("/"), "config"

    detected = browser_base_url()
    if not detected:
        return None, "none"

    if is_local_host(_split_host(detected)):
        lan_ip = detect_lan_ip()
        if not lan_ip:
            return None, "loopback-only"
        parsed = urlsplit(detected)
        port = f":{parsed.port}" if parsed.port else ""
        return f"{parsed.scheme}://{lan_ip}{port}{parsed.path or '/'}".rstrip("/"), "detected-lan"

    return detected, "detected"


def build_bind_url(
    raw_ticket: str,
    *,
    base_url: str | None = None,
    resolved: tuple[str | None, str] | None = None,
) -> str:
    """Assemble the ticket into a scan URL (explicit > config > browser address auto-inference)."""
    base, _source = resolved if resolved is not None else resolve_base_url(base_url)
    suffix = "?" + urlencode({QUERY_PARAM: raw_ticket})
    if not base:
        return suffix
    return base.rstrip("/") + suffix


def is_reachable_by_phone(url: str) -> bool:
    """Rough check: a phone cannot open addresses like localhost / 127.0.0.1."""
    lowered = (url or "").lower()
    if not lowered.startswith("http"):
        return False
    return not is_local_host(_split_host(lowered))


def extract_ticket(raw: str | None) -> str | None:
    """Extract and validate the ticket format from the query parameter."""
    value = (raw or "").strip()
    return value if looks_like_bind_ticket(value) else None


# ---------------------------------------------------------------------------
# 1. Desktop: create a ticket
# ---------------------------------------------------------------------------
def request_ticket(
    ctx: OwnerContext,
    *,
    base_url: str | None = None,
) -> TicketHandle:
    """An authenticated device starts a binding request and generates a one-time ticket."""
    ensure_authenticated(ctx)
    if not ctx.device_id:
        raise AuthRequiredError("The current device has no device credential and cannot start QR binding")

    settings = get_settings()
    if tickets.count_active(ctx.owner_id) >= settings.bind_ticket_active_limit:
        # Automatically cancel the oldest unused ticket so the user is not blocked by themselves
        _cancel_oldest_active(ctx)
        if tickets.count_active(ctx.owner_id) >= settings.bind_ticket_active_limit:
            raise BindingError(MSG_EXHAUSTED)

    raw = generate_bind_ticket()
    row = tickets.create_ticket(
        ctx.owner_id,
        ctx.device_id,
        hash_token(raw),
        ttl_seconds=settings.bind_ticket_ttl_seconds,
    )
    resolved = resolve_base_url(base_url)
    handle = TicketHandle(
        ticket_id=row["id"],
        raw_ticket=raw,
        url=build_bind_url(raw, base_url=base_url, resolved=resolved),
        expires_at=row.get("expires_at"),
        ttl_seconds=settings.bind_ticket_ttl_seconds,
        url_source=resolved[1],
    )
    logger.info(
        "QR binding ticket created: owner=%s device=%s ticket=%s",
        ctx.owner_id,
        ctx.device_id,
        handle.ticket_id,
    )
    return handle


def _cancel_oldest_active(ctx: OwnerContext) -> None:
    rows = [
        row
        for row in tickets.list_for_owner(ctx.owner_id, limit=20)
        if row.get("state") in tickets.ACTIVE_STATES
    ]
    if not rows:
        return
    oldest = sorted(rows, key=lambda r: str(r.get("created_at") or ""))[0]
    try:
        tickets.mark_cancelled(ctx.owner_id, oldest["id"])
    except Exception as exc:  # noqa: BLE001 - cleanup failure does not block the main flow
        logger.warning("Failed to cancel old ticket: %s", exc)


# ---------------------------------------------------------------------------
# 2. Desktop: query status (polling)
# ---------------------------------------------------------------------------
def status(ctx: OwnerContext, ticket_id: str) -> dict[str, Any] | None:
    """Return a sanitized status; raises PermissionDeniedError when the ticket is not the current Owner's."""
    ensure_authenticated(ctx)
    try:
        row = tickets.get_for_owner(ctx.owner_id, ticket_id)
    except ValidationError:
        return None
    if row is None:
        return None

    # If expired, advance the state to expired in place so the UI need not check time itself
    if row.get("state") in tickets.ACTIVE_STATES and _is_past(row.get("expires_at")):
        tickets.expire_stale(ctx.owner_id)
        row = tickets.get_for_owner(ctx.owner_id, ticket_id) or row

    view = tickets.public_ticket_view(row) or {}
    view["remaining_seconds"] = remaining_seconds(row.get("expires_at"))
    view["device_token_issued"] = row.get("state") == tickets.STATE_CONSUMED
    return view


# ---------------------------------------------------------------------------
# 3. Desktop: approve / reject / cancel
# ---------------------------------------------------------------------------
def approve(ctx: OwnerContext, ticket_id: str) -> dict[str, Any]:
    """Approve the phone's binding request (only for the current Owner's tickets)."""
    ensure_authenticated(ctx)
    row = _require_own_ticket(ctx, ticket_id)
    if row.get("state") == tickets.STATE_APPROVED:
        return tickets.public_ticket_view(row)  # idempotent
    if _is_past(row.get("expires_at")):
        tickets.expire_stale(ctx.owner_id)
        raise BindingError("The QR code has expired. Please generate a new one.")

    updated = tickets.mark_approved(ctx.owner_id, ticket_id)
    if updated is None:
        raise BindingError("Cannot approve in the current state (the phone may not have requested yet, or the ticket is invalid).")
    logger.info("QR binding approved: owner=%s ticket=%s", ctx.owner_id, ticket_id)
    return tickets.public_ticket_view(updated)


def reject(ctx: OwnerContext, ticket_id: str) -> dict[str, Any] | None:
    """Reject a request / revert a ticket that was approved but not yet claimed by the phone."""
    ensure_authenticated(ctx)
    _require_own_ticket(ctx, ticket_id)
    updated = tickets.mark_rejected(ctx.owner_id, ticket_id)
    if updated is None:
        raise BindingError("This request has already been handled; no need to reject it again.")
    logger.info("QR binding rejected: owner=%s ticket=%s", ctx.owner_id, ticket_id)
    return tickets.public_ticket_view(updated)


def cancel(ctx: OwnerContext, ticket_id: str) -> dict[str, Any] | None:
    """Invalidate the ticket (even if the phone already has the link, it can no longer bind)."""
    ensure_authenticated(ctx)
    _require_own_ticket(ctx, ticket_id)
    updated = tickets.mark_cancelled(ctx.owner_id, ticket_id)
    logger.info("QR binding cancelled: owner=%s ticket=%s", ctx.owner_id, ticket_id)
    return tickets.public_ticket_view(updated)


def _require_own_ticket(ctx: OwnerContext, ticket_id: str) -> dict[str, Any]:
    row = tickets.get_for_owner(ctx.owner_id, ticket_id)
    if row is None:
        # Do not distinguish "does not exist" from "someone else's", to avoid enumeration
        raise PermissionDeniedError("The binding request does not exist or is not accessible")
    return row


# ---------------------------------------------------------------------------
# 4. Phone: inspect the ticket
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class TicketPreview:
    """Sanitized information shown on the phone (contains no sensitive data)."""

    ticket_id: str
    raw_ticket: str
    state: str
    expires_at: Any
    remaining_seconds: int
    owner_hint: str
    initiator_device_name: str | None
    requested_device_name: str | None

    @property
    def usable(self) -> bool:
        return self.state == tickets.STATE_PENDING and self.remaining_seconds > 0


def inspect_ticket(raw_ticket: str) -> TicketPreview:
    """Called when the page opens after the phone scans: validate existence / not expired / not used."""
    raw = extract_ticket(raw_ticket)
    if raw is None:
        raise BindingError(MSG_INVALID)

    row = tickets.get_by_hash(hash_token(raw))
    if row is None:
        raise BindingError(MSG_INVALID)

    state = row.get("state")
    remaining = remaining_seconds(row.get("expires_at"))

    if state == tickets.STATE_CONSUMED:
        raise BindingError("This binding link has already been used. Please generate a new QR code.")
    if state in tickets.FINAL_STATES or remaining <= 0:
        raise BindingError(MSG_INVALID)

    owner = _owner_display(row.get("owner_id"))
    initiator = _device_display(row.get("initiator_device_id"), row.get("owner_id"))

    return TicketPreview(
        ticket_id=row["id"],
        raw_ticket=raw,
        state=state,
        expires_at=row.get("expires_at"),
        remaining_seconds=remaining,
        owner_hint=owner,
        initiator_device_name=initiator,
        requested_device_name=row.get("requested_device_name"),
    )


def _owner_display(owner_id: str | None) -> str:
    """Expose only a sanitized Owner identifier; never return any Key/hash."""
    value = str(owner_id or "")
    if len(value) <= 8:
        return "Personal study space"
    return f"Owner {value[:8]}…"


def _device_display(device_id: Any, owner_id: Any) -> str | None:
    try:
        row = device_repository.get_device(str(device_id), str(owner_id))
    except Exception:  # noqa: BLE001
        return None
    return (row or {}).get("device_name")


# ---------------------------------------------------------------------------
# 5. Phone: submit the request
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class RequestResult:
    """Session credential returned to the phone after a successful request (stored only in session_state)."""

    ticket_id: str
    raw_ticket: str
    claim_secret: str
    state: str


def submit_request(
    raw_ticket: str,
    device_name: str,
    *,
    user_agent: str | None = None,
) -> RequestResult:
    """Phone submits a binding request: state pending → requested, returning the claim secret.

    **Validate the ticket itself first**: format → existence → state still pending → not expired.
    (The expiry check must happen here: the database's conditional update only looks at `state='pending'`
    and does not evaluate `expires_at`, so an expired ticket could otherwise still succeed.)
    """
    raw = extract_ticket(raw_ticket)
    if raw is None:
        raise BindingError(MSG_INVALID)

    name = (device_name or "").strip()
    if not name:
        raise ValidationError("Please enter a name for this device")
    if len(name) > device_repository.DEVICE_NAME_MAX:
        raise ValidationError(f"The device name cannot exceed {device_repository.DEVICE_NAME_MAX} characters")

    ticket_hash = hash_token(raw)
    row = tickets.get_by_hash(ticket_hash)
    if row is None:
        raise BindingError(MSG_INVALID)
    if row.get("state") != tickets.STATE_PENDING:
        raise BindingError(MSG_INVALID)
    if remaining_seconds(row.get("expires_at")) <= 0:
        # Also persist the expired state so the desktop / later queries see a consistent state
        try:
            tickets.expire_stale(row.get("owner_id") or "")
        except Exception:  # noqa: BLE001 - cleanup failure must not hide the "expired" fact
            logger.debug("Failed to mark ticket expired", exc_info=True)
        raise BindingError("The QR code has expired. Please generate a new one on the desktop.")

    claim = generate_bind_claim()
    updated = tickets.mark_requested(
        ticket_hash,
        claim_hash=hash_token(claim),
        device_name=name,
        user_agent=user_agent,
    )
    if updated is None:
        raise BindingError("This binding link has been used or is invalid. Please generate a new QR code on the desktop.")

    logger.info("QR binding request received: ticket=%s name=%r", updated.get("id"), name)
    return RequestResult(
        ticket_id=updated["id"],
        raw_ticket=raw,
        claim_secret=claim,
        state=updated.get("state") or tickets.STATE_REQUESTED,
    )


# ---------------------------------------------------------------------------
# 6. Phone: poll for approval
# ---------------------------------------------------------------------------
def request_status(raw_ticket: str) -> dict[str, Any]:
    """Phone queries the status of its own ticket (returns only state and time, not owner_id)."""
    raw = extract_ticket(raw_ticket)
    if raw is None:
        raise BindingError(MSG_INVALID)
    row = tickets.get_by_hash(hash_token(raw))
    if row is None:
        raise BindingError(MSG_INVALID)

    state = row.get("state")
    remaining = remaining_seconds(row.get("expires_at"))
    if state in (tickets.STATE_PENDING, tickets.STATE_REQUESTED) and remaining <= 0:
        state = tickets.STATE_EXPIRED

    return {
        "state": state,
        "remaining_seconds": remaining,
        "device_name": row.get("requested_device_name"),
        "approved": state == tickets.STATE_APPROVED,
        "closed": state in tickets.FINAL_STATES or remaining <= 0,
    }


# ---------------------------------------------------------------------------
# 7. Phone: claim the new device Token
# ---------------------------------------------------------------------------
def claim(raw_ticket: str, claim_secret: str) -> BindResult:
    """Exchange an "approved" ticket for an independent new device Token using the claim secret."""
    raw = extract_ticket(raw_ticket)
    claim_value = (claim_secret or "").strip()
    if raw is None or not looks_like_bind_claim(claim_value):
        raise BindingError(MSG_INVALID)

    token = generate_device_token()
    result = tickets.claim_device(
        hash_token(raw),
        hash_token(claim_value),
        hash_token(token),
    )
    if result is None:
        raise BindingError(
            "Not approved yet, or this link has been used/expired. Please confirm and generate a new QR code on the desktop."
        )

    logger.info(
        "QR binding succeeded: owner=%s device=%s name=%r",
        result["owner_id"],
        result["device_id"],
        result["device_name"],
    )
    return BindResult(
        owner_id=result["owner_id"],
        device_id=result["device_id"],
        device_name=result["device_name"] or "Scanned device",
        device_token=token,
    )


# ---------------------------------------------------------------------------
# 8. Phone: cancel
# ---------------------------------------------------------------------------
def cancel_from_phone(raw_ticket: str) -> bool:
    raw = extract_ticket(raw_ticket)
    if raw is None:
        return False
    return tickets.cancel_by_hash(hash_token(raw))


# ---------------------------------------------------------------------------
# 9. Invalidate tickets when a device is revoked
# ---------------------------------------------------------------------------
def on_device_revoked(owner_id: str, device_id: str) -> int:
    """Called after a device is revoked: invalidate the unfinished tickets it initiated."""
    try:
        return tickets.cancel_active_for_device(owner_id, device_id)
    except Exception as exc:  # noqa: BLE001 - cancellation failure must not block the revocation itself
        logger.warning("Failed to invalidate device tickets: %s", exc)
        return 0


# ---------------------------------------------------------------------------
# Utilities
# ---------------------------------------------------------------------------
def _parse(value: Any) -> datetime | None:
    if value is None:
        return None
    try:
        parsed = value if isinstance(value, datetime) else datetime.fromisoformat(
            str(value).replace("Z", "+00:00")
        )
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def remaining_seconds(expires_at: Any, *, now: datetime | None = None) -> int:
    """Seconds remaining until expiry (0 if already expired)."""
    parsed = _parse(expires_at)
    if parsed is None:
        return 0
    current = now or datetime.now(timezone.utc)
    delta = parsed - current
    return max(0, int(delta.total_seconds()))


def _is_past(value: Any) -> bool:
    return remaining_seconds(value) <= 0


def format_remaining(seconds: int) -> str:
    """Format seconds as mm:ss."""
    total = max(0, int(seconds))
    return f"{total // 60:02d}:{total % 60:02d}"


__all__ = [
    "BindingError",
    "MSG_EXHAUSTED",
    "MSG_INVALID",
    "QUERY_PARAM",
    "RequestResult",
    "TicketHandle",
    "TicketPreview",
    "approve",
    "browser_base_url",
    "build_bind_url",
    "cancel",
    "cancel_from_phone",
    "claim",
    "detect_lan_ip",
    "extract_ticket",
    "format_remaining",
    "inspect_ticket",
    "is_local_host",
    "is_private_host",
    "is_reachable_by_phone",
    "on_device_revoked",
    "reject",
    "remaining_seconds",
    "request_status",
    "request_ticket",
    "resolve_base_url",
    "status",
    "submit_request",
]
