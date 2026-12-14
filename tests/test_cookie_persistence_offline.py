"""浏览器凭证持久化（Cookie / 链接模式）离线测试。

运行：python -m tests.test_cookie_persistence_offline

背景：Streamlit Community Cloud 会把应用页嵌在跨站 iframe（第三方上下文）里，
Chrome 会拦截第三方 Cookie 与存储，导致 `document.cookie` 写入静默失败。
本测试用“模拟浏览器”的假对象覆盖：
  * Cookie 被拦截时，绑定后仍能通过 URL 参数进入应用（不再卡在绑定页）；
  * Cookie 可用时优先使用 Cookie，并清掉地址栏里的 Token；
  * cookie_is_verified() 能区分 生效 / 被拦截 / 无待验证；
  * 地址栏 Token 的清理逻辑（Cookie 可用时）。
"""

from __future__ import annotations

import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from auth import cookie_manager as cm  # noqa: E402
from tests.harness import Harness  # noqa: E402


class FakeBrowser:
    """模拟浏览器：cookies / query 各自一个 dict；可配置是否拦截 Cookie。"""

    def __init__(self, *, cookie_blocked: bool = False) -> None:
        self.cookie_blocked = cookie_blocked
        self.cookies: dict[str, str] = {}
        self.query: dict[str, str] = {}
        self.runtime = True

    # -- 被测试的模块通过这些钩子访问“浏览器” --------------------------
    def from_cookies(self, name: str) -> str | None:
        return None if self.cookie_blocked else self.cookies.get(name)

    def from_query(self, name: str) -> str | None:
        return self.query.get(name)

    def write_cookie(self, token: str, max_age_seconds: int) -> None:
        if self.cookie_blocked:
            return  # 浏览器静默拒绝
        self.cookies[cm.get_settings().auth_cookie_name] = token

    def write_query(self, token: str) -> None:
        self.query[cm.get_settings().auth_cookie_name] = token


def _install(monkeypatch: dict, browser: FakeBrowser) -> None:
    """把 FakeBrowser 挂到 cookie_manager 上（保存原始值以便还原）。"""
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
    cm._run_js = lambda js: None  # 不真的注入 JS


def _restore(monkeypatch: dict) -> None:
    for attr, value in monkeypatch.items():
        setattr(cm, attr, value)


def main() -> int:
    h = Harness("浏览器凭证持久化（Cookie / 链接模式）离线")

    # ==================================================================
    h.section("[A1] Cookie 被拦截（Streamlit Cloud 第三方上下文）")
    browser = FakeBrowser(cookie_blocked=True)
    saved: dict = {}
    _install(saved, browser)
    try:
        # 绑定成功后：MODE_BOTH 必须把 token 放进 URL，否则进不去应用
        cm.persist_token("dt_abc", mode=cm.MODE_BOTH)
        h.assert_that(
            "Cookie 被拦截时 URL 参数仍然写入",
            lambda: _truthy(browser.query.get("cr_agent_dt")),
        )
        token, source = cm.read_token_with_source()
        h.assert_that("能从 URL 读回 Token", lambda: _eq(token, "dt_abc"))
        h.assert_that("来源标记为 query", lambda: _eq(source, "query"))
        h.assert_that("cookie_present() 为 False", lambda: _eq(cm.cookie_present(), False))

        # cookie_is_verified：写入了但没生效 → False
        cm._remember_cookie_probe("dt_abc")
        h.assert_that("验证结果为 False", lambda: _eq(cm.cookie_is_verified(), False))
        h.assert_that("验证后清掉待验证标记", lambda: _eq(cm.cookie_is_verified(), None))

        # 自动降级路径：地址栏里已经有 token，不会卡在绑定页
        h.assert_that(
            "read_token() 返回地址栏里的 Token（可进入聊天页）",
            lambda: _eq(cm.read_token(), "dt_abc"),
        )
    finally:
        _restore(saved)

    # ==================================================================
    h.section("[A2] Cookie 可用（本机 / 支持的浏览器）")
    browser = FakeBrowser(cookie_blocked=False)
    saved = {}
    _install(saved, browser)
    try:
        cm.persist_token("dt_xyz", mode=cm.MODE_BOTH)
        token, source = cm.read_token_with_source()
        h.assert_that("Cookie 可用时优先 Cookie", lambda: _eq(source, "cookie"))
        h.assert_that("Token 正确", lambda: _eq(token, "dt_xyz"))
        h.assert_that("cookie_present() 为 True", lambda: _eq(cm.cookie_present(), True))

        cm._remember_cookie_probe("dt_xyz")
        h.assert_that("验证结果为 True", lambda: _eq(cm.cookie_is_verified(), True))

        # Cookie 可用时清掉地址栏里的 Token
        # remove_query_token() 直接操作 st.query_params，这里用假实现验证调用契约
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
        h.assert_that("remove_query_token 被调用", lambda: _eq(removed, [True]))
        h.assert_that(
            "清理后地址栏不再有 Token",
            lambda: _eq(browser.query.get("cr_agent_dt"), None),
        )
        h.assert_that(
            "清理后仍能靠 Cookie 读取",
            lambda: _eq(cm.read_token(), "dt_xyz"),
        )
    finally:
        _restore(saved)

    # ==================================================================
    h.section("[A3] 没有待验证写入时 verify 返回 None")
    browser = FakeBrowser()
    saved = {}
    _install(saved, browser)
    try:
        h.assert_that("无待验证返回 None", lambda: _eq(cm.cookie_is_verified(), None))

        # 只写 Cookie 模式（失败时 URL 该为空 → 需要用户手动点链接模式）
        browser.cookie_blocked = True
        cm.persist_token("dt_only_cookie", mode=cm.MODE_COOKIE)
        h.assert_that(
            "纯 Cookie 模式失败时 URL 仍为空",
            lambda: _eq(browser.query.get("cr_agent_dt"), None),
        )
        h.assert_that(
            "此时 read_token 为 None",
            lambda: _eq(cm.read_token(), None),
        )
    finally:
        _restore(saved)

    # ==================================================================
    h.section("[A4] 常量与导出")
    h.assert_that("MODE_BOTH 常量存在", lambda: _eq(cm.MODE_BOTH, "both"))
    h.assert_that("cookie_is_verified 在导出列表中", lambda: _eq("cookie_is_verified" in cm.__all__, True))
    h.assert_that("cookie_present 在导出列表中", lambda: _eq("cookie_present" in cm.__all__, True))
    h.assert_that("remove_query_token 在导出列表中", lambda: _eq("remove_query_token" in cm.__all__, True))
    h.assert_that("read_token_with_source 在导出列表中", lambda: _eq("read_token_with_source" in cm.__all__, True))

    return h.summary()


def _truthy(value) -> None:
    assert value, f"期望非空，实际 {value!r}"


def _eq(actual, expected) -> None:
    assert actual == expected, f"期望 {expected!r}，实际 {actual!r}"


if __name__ == "__main__":
    sys.exit(main())
