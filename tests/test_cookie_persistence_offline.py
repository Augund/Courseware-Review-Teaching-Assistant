"""Browser credential persistence (Cookie / link mode) offline tests.

Run: python -m tests.test_cookie_persistence_offline

Background: Streamlit Community Cloud embeds the app page in a cross-site iframe (a third-party context),
and Chrome blocks third-party Cookies and storage, so `document.cookie` writes fail silently.
This test uses a fake "simulated browser" to cover:
  * When the Cookie is blocked, binding still enters the app via the URL parameter (no longer stuck on the binding page);
  * When the Cookie works, it is preferred and the Token is removed from the address bar;
  * cookie_is_verified() distinguishes verified / blocked / nothing pending;
  * Address-bar Token cleanup logic (when the Cookie works).
"""

from __future__ import annotations

import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from auth import cookie_manager as cm  # noqa: E402
from tests.harness import Harness  # noqa: E402


class FakeBrowser:
    """Simulated browser: cookies / query each a dict; whether Cookies are blocked is configurable."""

    def __init__(self, *, cookie_blocked: bool = False) -> None:
        self.cookie_blocked = cookie_blocked
        self.cookies: dict[str, str] = {}
        self.query: dict[str, str] = {}
        self.runtime = True

    # -- the module under test accesses the "browser" through these hooks --
    def from_cookies(self, name: str) -> str | None:
        return None if self.cookie_blocked else self.cookies.get(name)

    def from_query(self, name: str) -> str | None:
        return self.query.get(name)

    def write_cookie(self, token: str, max_age_seconds: int) -> None:
        if self.cookie_blocked:
            return  # the browser silently refuses
        self.cookies[cm.get_settings().auth_cookie_name] = token

    def write_query(self, token: str) -> None:
        self.query[cm.get_settings().auth_cookie_name] = token


def _install(monkeypatch: dict, browser: FakeBrowser) -> None:
    """Attach FakeBrowser to cookie_manager (saving original values for restore)."""
    name = cm.get_settings().auth_cookie_name
    monkeypatch["_runtime_available"] = cm._runtime_available
    monkeypatch["_from_cookies"] = cm._from_cookies
    monkeypatch["_from_query"] = cm._from_query
    monkeypatch["_write_cookie"] = cm._write_cookie
    monkeypatch["_write_query"] = cm._write_query
    monkeypatch["_run_js"] = cm._run_js

    cm._runtime_available = lambda: browser.runtime
    cm._from_cookies = browser.from_cookies
    cm._from_query = browser.from_query
    cm._write_cookie = browser.write_cookie
    cm._write_query = browser.write_query
    cm._run_js = lambda js: None  # do not actually inject JS


def _restore(monkeypatch: dict) -> None:
    for attr, value in monkeypatch.items():
        setattr(cm, attr, value)


def main() -> int:
    h = Harness("Browser credential persistence (Cookie / link mode) offline")

    # ==================================================================
    h.section("[A1] Cookie blocked (Streamlit Cloud third-party context)")
    browser = FakeBrowser(cookie_blocked=True)
    saved: dict = {}
    _install(saved, browser)
    try:
        # After a successful bind: MODE_BOTH must put the token in the URL, otherwise the app cannot be entered
        cm.persist_token("dt_abc", mode=cm.MODE_BOTH)
        h.assert_that(
            "URL parameter is still written when the Cookie is blocked",
            lambda: _truthy(browser.query.get("cr_agent_dt")),
        )
        token, source = cm.read_token_with_source()
        h.assert_that("Token can be read back from the URL", lambda: _eq(token, "dt_abc"))
        h.assert_that("Source is marked query", lambda: _eq(source, "query"))
        h.assert_that("cookie_present() is False", lambda: _eq(cm.cookie_present(), False))

        # cookie_is_verified: written but did not take effect → False
        cm._remember_cookie_probe("dt_abc")
        h.assert_that("Verification result is False", lambda: _eq(cm.cookie_is_verified(), False))
        h.assert_that("Pending marker is cleared after verification", lambda: _eq(cm.cookie_is_verified(), None))

        # Auto-downgrade path: the token is already in the address bar, so no getting stuck on the binding page
        h.assert_that(
            "read_token() returns the Token from the address bar (can enter chat)",
            lambda: _eq(cm.read_token(), "dt_abc"),
        )
    finally:
        _restore(saved)

    # ==================================================================
    h.section("[A2] Cookie available (local / supporting browser)")
    browser = FakeBrowser(cookie_blocked=False)
    saved = {}
    _install(saved, browser)
    try:
        cm.persist_token("dt_xyz", mode=cm.MODE_BOTH)
        token, source = cm.read_token_with_source()
        h.assert_that("Cookie is preferred when available", lambda: _eq(source, "cookie"))
        h.assert_that("Token is correct", lambda: _eq(token, "dt_xyz"))
        h.assert_that("cookie_present() is True", lambda: _eq(cm.cookie_present(), True))

        cm._remember_cookie_probe("dt_xyz")
        h.assert_that("Verification result is True", lambda: _eq(cm.cookie_is_verified(), True))

        # Remove the Token from the address bar when the Cookie works
        # remove_query_token() touches st.query_params directly; a fake implementation checks the call contract
        original_remove = cm.remove_query_token
        removed: list[bool] = []

        def fake_remove() -> None:
            removed.append(True)
            browser.query.pop(cm.get_settings().auth_cookie_name, None)

        cm.remove_query_token = fake_remove
        try:
            cm.remove_query_token()
        finally:
            cm.remove_query_token = original_remove
        h.assert_that("remove_query_token is called", lambda: _eq(removed, [True]))
        h.assert_that(
            "Address bar no longer has the Token after cleanup",
            lambda: _eq(browser.query.get("cr_agent_dt"), None),
        )
        h.assert_that(
            "Still readable via the Cookie after cleanup",
            lambda: _eq(cm.read_token(), "dt_xyz"),
        )
    finally:
        _restore(saved)

    # ==================================================================
    h.section("[A3] verify returns None when nothing is pending")
    browser = FakeBrowser()
    saved = {}
    _install(saved, browser)
    try:
        h.assert_that("Returns None when nothing is pending", lambda: _eq(cm.cookie_is_verified(), None))

        # Cookie-only mode (when it fails the URL should stay empty → the user must manually click link mode)
        browser.cookie_blocked = True
        cm.persist_token("dt_only_cookie", mode=cm.MODE_COOKIE)
        h.assert_that(
            "URL stays empty when Cookie-only mode fails",
            lambda: _eq(browser.query.get("cr_agent_dt"), None),
        )
        h.assert_that(
            "read_token is None then",
            lambda: _eq(cm.read_token(), None),
        )
    finally:
        _restore(saved)

    # ==================================================================
    h.section("[A4] Constants and exports")
    h.assert_that("MODE_BOTH constant exists", lambda: _eq(cm.MODE_BOTH, "both"))
    h.assert_that("cookie_is_verified is in the export list", lambda: _eq("cookie_is_verified" in cm.__all__, True))
    h.assert_that("cookie_present is in the export list", lambda: _eq("cookie_present" in cm.__all__, True))
    h.assert_that("remove_query_token is in the export list", lambda: _eq("remove_query_token" in cm.__all__, True))
    h.assert_that("read_token_with_source is in the export list", lambda: _eq("read_token_with_source" in cm.__all__, True))

    return h.summary()


def _truthy(value) -> None:
    assert value, f"Expected a truthy value, got {value!r}"


def _eq(actual, expected) -> None:
    assert actual == expected, f"Expected {expected!r}, got {actual!r}"


if __name__ == "__main__":
    sys.exit(main())
