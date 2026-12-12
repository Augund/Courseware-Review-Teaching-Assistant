"""第四阶段 · 应用冒烟测试（Streamlit AppTest）。

运行：python -m tests.test_app_smoke

AppTest 会在无浏览器环境下真实执行 app.py，能抓到：
  * 导入错误 / 语法错误
  * set_page_config 之类的运行时限制
  * 未绑定设备时的渲染路径
  * st.stop() 之后仍继续执行之类的逻辑错误
"""

from __future__ import annotations

import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tests.harness import Harness  # noqa: E402

APP_PATH = str(Path(__file__).resolve().parents[1] / "app.py")


def main() -> int:
    h = Harness("第四阶段 · 应用冒烟测试")

    from streamlit.testing.v1 import AppTest

    # ------------------------------------------------------------------
    h.section("[1/3] 冷启动（无设备凭证）")
    at = AppTest.from_file(APP_PATH, default_timeout=120)
    h.check("app.py 可以被执行", lambda: at.run())
    h.assert_that("没有未捕获异常", lambda: _no_exception(at))

    text = _all_text(at)
    h.assert_that(
        "显示了绑定或初始化界面",
        lambda: _any_in(text, ["绑定", "Owner", "初始化", "首次"]),
    )
    h.assert_that(
        "没有提前渲染聊天界面",
        lambda: not _any_in(text, ["历史会话"]),
    )

    # ------------------------------------------------------------------
    h.section("[2/3] 页面结构")
    h.assert_that(
        "注册了至少一个页面元素",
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
    h.section("[3/3] 重复运行（模拟刷新）")
    h.check("第二次 run 不报错", lambda: at.run())
    h.assert_that("重复运行仍无异常", lambda: _no_exception(at))

    return h.summary()


# ---------------------------------------------------------------------------
def _no_exception(at) -> None:
    assert not at.exception, f"应用抛异常：{[str(e.value) for e in at.exception]}"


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
    assert actual > expected, f"期望 > {expected}，实际 {actual}"


if __name__ == "__main__":
    sys.exit(main())
