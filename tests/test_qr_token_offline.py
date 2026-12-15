"""Phase 5 · QR binding pure-logic tests (offline, no Supabase).

Run: python -m tests.test_qr_token_offline

Coverage (zero network, zero database):
  * Ticket/claim secret format and high entropy;
  * QR link construction: carries only the ticket, never the Owner Key / Device Token;
  * Phone reachability check (localhost cannot be opened);
  * Remaining time and mm:ss formatting;
  * Fallback result when QR is unavailable;
  * Link parameter parsing tolerance.
"""

from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from auth.tokens import (  # noqa: E402
    generate_bind_claim,
    generate_bind_ticket,
    hash_token,
    looks_like_bind_claim,
    looks_like_bind_ticket,
    looks_like_device_token,
    looks_like_owner_key,
)
from services import device_binding_service as binding  # noqa: E402
from services.qr_service import generate_qr_png, render_qr  # noqa: E402
from tests.harness import Harness  # noqa: E402


def main() -> int:
    h = Harness("Phase 5 · QR binding pure logic")

    # ==================================================================
    h.section("[A1] Ticket and claim secret format")
    ticket = generate_bind_ticket()
    claim = generate_bind_claim()
    h.assert_that("Ticket starts with bt_", lambda: _eq(ticket.startswith("bt_"), True))
    h.assert_that("Ticket format is valid", lambda: _eq(looks_like_bind_ticket(ticket), True))
    h.assert_that("claim starts with bc_", lambda: _eq(claim.startswith("bc_"), True))
    h.assert_that("claim format is valid", lambda: _eq(looks_like_bind_claim(claim), True))
    h.assert_that(
        "Ticket is long enough (>= 40)", lambda: _eq(len(ticket) >= 40, True)
    )
    h.assert_that(
        "Two generated tickets differ", lambda: _eq(generate_bind_ticket() == ticket, False)
    )
    h.assert_that(
        "Ticket is not misclassified as a Device Token / Owner Key",
        lambda: _eq(
            (looks_like_device_token(ticket), looks_like_owner_key(ticket)),
            (False, False),
        ),
    )
    h.assert_that(
        "claim is not misclassified as a ticket",
        lambda: _eq(looks_like_bind_ticket(claim), False),
    )
    h.assert_that(
        "Hash is 64 hex characters", lambda: _eq(len(hash_token(ticket)), 64)
    )
    h.assert_that(
        "Invalid strings are not accepted",
        lambda: _eq(
            (looks_like_bind_ticket("bt_"), looks_like_bind_claim("ok_abc")),
            (False, False),
        ),
    )

    # ==================================================================
    h.section("[A2] QR link construction")
    url = binding.build_bind_url(ticket, base_url="https://my-app.streamlit.app")
    h.assert_that(
        "Link uses base_url",
        lambda: _eq(url.startswith("https://my-app.streamlit.app?"), True),
    )
    h.assert_that("Link carries the ticket parameter", lambda: _eq(f"{binding.QUERY_PARAM}={ticket}" in url, True))
    h.assert_that("Link contains no dt_ device credential", lambda: _eq("dt_" in url, False))
    h.assert_that("Link contains no ok_ Owner Key", lambda: _eq("ok_" in url, False))

    relative = binding.build_bind_url(ticket)
    h.assert_that(
        "Returns a relative path when no address is configured",
        lambda: _eq(relative.startswith("?"), True),
    )

    h.assert_that(
        "localhost address cannot be opened by a phone",
        lambda: _eq(binding.is_reachable_by_phone("http://localhost:8501/?x=1"), False),
    )
    h.assert_that(
        "127.0.0.1 is not reachable",
        lambda: _eq(binding.is_reachable_by_phone("http://127.0.0.1:8501/"), False),
    )
    h.assert_that(
        "LAN IP is reachable",
        lambda: _eq(binding.is_reachable_by_phone("http://192.168.1.10:8501/"), True),
    )
    h.assert_that(
        "Public https is reachable",
        lambda: _eq(binding.is_reachable_by_phone("https://x.streamlit.app/"), True),
    )
    h.assert_that(
        "Relative path is judged unreachable",
        lambda: _eq(binding.is_reachable_by_phone("?bind_ticket=bt_x"), False),
    )

    # ==================================================================
    h.section("[A3] Ticket parameter parsing")
    h.assert_that("Valid ticket is returned as-is", lambda: _eq(binding.extract_ticket(ticket), ticket))
    h.assert_that("Whitespace-padded value is still recognized", lambda: _eq(binding.extract_ticket(f"  {ticket} "), ticket))
    h.assert_that("Invalid value returns None", lambda: _eq(binding.extract_ticket("hacked"), None))
    h.assert_that("Empty value returns None", lambda: _eq(binding.extract_ticket(""), None))
    h.assert_that("None returns None", lambda: _eq(binding.extract_ticket(None), None))

    # ==================================================================
    h.section("[A3b] Application address auto-inference (no APP_BASE_URL needed)")
    h.assert_that("localhost is judged local", lambda: _eq(binding.is_local_host("localhost"), True))
    h.assert_that("127.0.0.1 is judged local", lambda: _eq(binding.is_local_host("127.0.0.1"), True))
    h.assert_that("0.0.0.0 is judged local", lambda: _eq(binding.is_local_host("0.0.0.0"), True))
    h.assert_that("LAN IP is not judged local", lambda: _eq(binding.is_local_host("192.168.1.5"), False))
    h.assert_that(
        "Public domain is not judged local",
        lambda: _eq(binding.is_local_host("my-app.streamlit.app"), False),
    )
    h.assert_that(
        "Private address detection",
        lambda: _eq(
            (
                binding.is_private_host("10.1.2.3"),
                binding.is_private_host("192.168.0.2"),
                binding.is_private_host("172.20.1.1"),
                binding.is_private_host("8.8.8.8"),
            ),
            (True, True, True, False),
        ),
    )
    h.assert_that(
        "Browser address unavailable outside Streamlit",
        lambda: _eq(binding.browser_base_url(), None),
    )

    explicit_base, explicit_source = binding.resolve_base_url("https://a.streamlit.app/")
    h.assert_that("Explicit address takes priority", lambda: _eq(explicit_base, "https://a.streamlit.app"))
    h.assert_that("Explicit source marker", lambda: _eq(explicit_source, "explicit"))
    h.assert_that(
        "Trailing slash does not produce double slashes",
        lambda: _eq(
            binding.build_bind_url(ticket, resolved=("https://a.streamlit.app/", "explicit")),
            f"https://a.streamlit.app?{binding.QUERY_PARAM}={ticket}",
        ),
    )

    _detected_base, detected_source = binding.resolve_base_url()
    h.assert_that(
        "Source is a known value when neither config nor browser info exists",
        lambda: _eq(detected_source in {"none", "loopback-only", "detected", "detected-lan"}, True),
    )
    h.assert_that(
        "Falls back to a relative path when no address can be determined",
        lambda: _eq(
            binding.build_bind_url(ticket, resolved=(None, "none")),
            f"?{binding.QUERY_PARAM}={ticket}",
        ),
    )

    # Simulate different browser addresses (st.context.url) to verify "no APP_BASE_URL needed"
    import streamlit as st

    cases = {
        "https://my-app.streamlit.app/": ("https://my-app.streamlit.app", "detected"),
        "https://my-app.streamlit.app": ("https://my-app.streamlit.app", "detected"),
        "http://192.168.1.5:8501/": ("http://192.168.1.5:8501", "detected"),
    }
    for browser_url, expected in cases.items():
        h.assert_that(
            f"Browser address {browser_url} automatically becomes the scan address",
            lambda u=browser_url, e=expected: _eq(_resolve_with_url(binding, st, u), e),
        )

    for loopback in ("http://localhost:8501/", "http://127.0.0.1:8501/"):
        h.assert_that(
            f"{loopback} is automatically replaced with the LAN IP",
            lambda u=loopback: _loopback_replaced(binding, st, u),
        )

    # ==================================================================
    h.section("[A4] Remaining time and formatting")
    now = datetime(2026, 12, 14, 3, 0, 0, tzinfo=timezone.utc)
    h.assert_that(
        "300 seconds in the future",
        lambda: _eq(binding.remaining_seconds(now + timedelta(seconds=300), now=now), 300),
    )
    h.assert_that(
        "Expired returns 0",
        lambda: _eq(binding.remaining_seconds(now - timedelta(seconds=5), now=now), 0),
    )
    h.assert_that(
        "ISO string is parseable",
        lambda: _eq(
            binding.remaining_seconds((now + timedelta(seconds=90)).isoformat(), now=now),
            90,
        ),
    )
    h.assert_that(
        "Unparseable returns 0",
        lambda: _eq(binding.remaining_seconds("not-a-date", now=now), 0),
    )
    h.assert_that("None returns 0", lambda: _eq(binding.remaining_seconds(None, now=now), 0))
    h.assert_that("Formats 300 seconds", lambda: _eq(binding.format_remaining(300), "05:00"))
    h.assert_that("Formats 59 seconds", lambda: _eq(binding.format_remaining(59), "00:59"))
    h.assert_that("Negative formats to 00:00", lambda: _eq(binding.format_remaining(-3), "00:00"))

    # ==================================================================
    h.section("[A5] QR fallback")
    png = generate_qr_png("https://example.streamlit.app?bind_ticket=bt_x")
    if png is None:
        h.assert_that("Generation returns None when qrcode is not installed (degradable)", lambda: _eq(png, None))
        result = render_qr("https://example.streamlit.app?bind_ticket=bt_x")
        h.assert_that("Fallback result has available=False", lambda: _eq(result.available, False))
        h.assert_that("Fallback keeps the original link", lambda: _eq(result.url.startswith("https://"), True))
        h.assert_that("Fallback gives a readable reason", lambda: _eq(bool(result.reason), True))
    else:
        h.assert_that("Generates PNG when qrcode is installed", lambda: _eq(png[:8], b"\x89PNG\r\n\x1a\n"))

    relative_qr = render_qr("?bind_ticket=bt_x")
    h.assert_that("Relative address generates no QR code", lambda: _eq(relative_qr.available, False))
    empty_qr = render_qr("")
    h.assert_that("Empty address generates no QR code", lambda: _eq(empty_qr.available, False))

    return h.summary()


def _eq(actual, expected) -> None:
    assert actual == expected, f"Expected {expected!r}, got {actual!r}"


class _FakeBrowserContext:
    """Simulates st.context, providing only the url field (a real browser carries this value)."""

    def __init__(self, url: str | None) -> None:
        self.url = url


def _with_browser_url(st_module, url: str | None):
    """Temporarily replace st.context and return a restore function."""
    original = st_module.context
    st_module.context = _FakeBrowserContext(url)

    def restore() -> None:
        st_module.context = original

    return restore


def _resolve_with_url(binding_module, st_module, url: str):
    restore = _with_browser_url(st_module, url)
    try:
        return binding_module.resolve_base_url()
    finally:
        restore()


def _loopback_replaced(binding_module, st_module, url: str) -> None:
    base, source = _resolve_with_url(binding_module, st_module, url)
    if source == "loopback-only":
        # When no LAN IP can be detected, prefer to return none rather than an address the phone cannot open
        assert base is None, f"Should not return an address when loopback-only, got {base!r}"
        return
    assert source == "detected-lan", f"Expected detected-lan, got {source}"
    assert base is not None and "localhost" not in base and "127.0.0.1" not in base, base
    port = url.rsplit(":", 1)[-1].strip("/")
    assert base.endswith(f":{port}"), f"Port should be kept: {base}"


if __name__ == "__main__":
    sys.exit(main())
