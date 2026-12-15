"""Phase 4 · Application smoke test (Streamlit AppTest).

Run: python -m tests.test_app_smoke

AppTest really executes app.py without a browser, catching:
  * import errors / syntax errors
  * runtime restrictions such as set_page_config
  * the rendering path when the device is unbound
  * logic errors such as continuing to run after st.stop()
"""

from __future__ import annotations

import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tests.harness import Harness  # noqa: E402

APP_PATH = str(Path(__file__).resolve().parents[1] / "app.py")


def main() -> int:
    h = Harness("Phase 4 · Application smoke test")

    from streamlit.testing.v1 import AppTest

    # ------------------------------------------------------------------
    h.section("[1/3] Cold start (no device credential)")
    at = AppTest.from_file(APP_PATH, default_timeout=120)
    h.check("app.py can be executed", lambda: at.run())
    h.assert_that("No uncaught exceptions", lambda: _no_exception(at))

    text = _all_text(at)
    h.assert_that(
        "Shows the binding or initialization screen",
        lambda: _any_in(text, ["Bind", "Owner", "initialize", "First use"]),
    )
    h.assert_that(
        "Does not render the chat UI prematurely",
        lambda: not _any_in(text, ["Past sessions"]),
    )

    # ------------------------------------------------------------------
    h.section("[2/3] Page structure")
    h.assert_that(
        "At least one page element is registered",
        lambda: _gt(
            len(at.title) + len(at.header) + len(at.subheader) + len(at.markdown),
            0,
        ),
    )
    print(
        f"       markdown={len(at.markdown)} subheader={len(at.subheader)} "
        f"button={len(at.button)}"
    )

    # ------------------------------------------------------------------
    h.section("[3/3] Repeated run (simulated refresh)")
    h.check("Second run does not raise", lambda: at.run())
    h.assert_that("Repeated run still has no exceptions", lambda: _no_exception(at))

    return h.summary()


# ---------------------------------------------------------------------------
def _no_exception(at) -> None:
    assert not at.exception, f"App raised an exception: {[str(e.value) for e in at.exception]}"


def _all_text(at) -> str:
    parts: list[str] = []
    for collection in (at.markdown, at.title, at.header, at.subheader, at.caption, at.text):
        for element in collection:
            value = getattr(element, "value", "")
            if value:
                parts.append(str(value))
    return "\n".join(parts)


def _any_in(text: str, needles: list[str]) -> bool:
    return any(needle in text for needle in needles)


def _gt(actual, expected) -> None:
    assert actual > expected, f"Expected > {expected}, got {actual}"


if __name__ == "__main__":
    sys.exit(main())
