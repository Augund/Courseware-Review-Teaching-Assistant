"""QR code rendering (server-side PNG generation; no third-party short links or external QR services).

Why degrade: the deployment environment may not have `qrcode` installed (the local environment
for this project could not install it). A QR code is only a convenience to get the link onto the
phone faster; when it is unavailable, things should still work:
  * qrcode present → generate a PNG for phone scanning;
  * qrcode absent → show a **copyable/clickable link** directly on the page for the phone to open manually.

Either way, the link contains only a one-time ticket, never the Owner Key / Device Token.
"""

from __future__ import annotations

import io
import logging
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class QrResult:
    """QR code generation result."""

    png_bytes: bytes | None
    url: str
    available: bool
    reason: str | None = None


def generate_qr_png(url: str, *, box_size: int = 8, border: int = 2) -> bytes | None:
    """Generate a QR code PNG; returns None on failure (callers should fall back to a text link)."""
    target = (url or "").strip()
    if not target:
        return None
    try:
        import qrcode
        from qrcode.constants import ERROR_CORRECT_M
    except Exception as exc:  # noqa: BLE001 - qrcode not installed → degrade
        logger.info("qrcode is not installed; QR unavailable, falling back to a text link: %s", exc)
        return None

    try:
        qr = qrcode.QRCode(
            version=None,
            error_correction=ERROR_CORRECT_M,
            box_size=max(2, int(box_size)),
            border=max(0, int(border)),
        )
        qr.add_data(target)
        qr.make(fit=True)
        image = qr.make_image(fill_color="black", back_color="white")

        buffer = io.BytesIO()
        image.save(buffer, format="PNG")
        return buffer.getvalue()
    except Exception as exc:  # noqa: BLE001 - generation failure also degrades
        logger.warning("Failed to generate QR code; falling back to a text link: %s", exc)
        return None


def render_qr(url: str, **kwargs: Any) -> QrResult:
    """Return a QR result; when `available=False` callers should show a text link."""
    target = (url or "").strip()
    if not target:
        return QrResult(None, url, False, "The link is empty")
    if not target.startswith("http"):
        return QrResult(None, url, False, "A reachable application address has not been determined yet")

    png = generate_qr_png(target, **kwargs)
    if png is None:
        return QrResult(None, url, False, "qrcode is not installed in this environment; please open the link instead")
    return QrResult(png, url, True, None)


def qr_available() -> bool:
    """Whether the current environment can generate QR code images."""
    try:
        import qrcode  # noqa: F401

        return True
    except Exception:  # noqa: BLE001
        return False


__all__ = ["QrResult", "generate_qr_png", "qr_available", "render_qr"]
