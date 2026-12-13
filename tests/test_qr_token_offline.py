"""第五阶段 · 扫码绑定纯逻辑测试（离线，不碰 Supabase）。

运行：python -m tests.test_qr_token_offline

覆盖（零网络、零数据库）：
  * 票据/claim secret 的格式与高熵性；
  * 二维码链接的构造：只带票据，不带 Owner Key / Device Token；
  * 手机可达性判断（localhost 打不开）；
  * 剩余时间与 mm:ss 格式化；
  * 二维码不可用时的降级结果；
  * 链接参数解析容错。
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
    h = Harness("第五阶段 · 扫码绑定纯逻辑")

    # ==================================================================
    h.section("[A1] 票据与 claim secret 格式")
    ticket = generate_bind_ticket()
    claim = generate_bind_claim()
    h.assert_that("票据以 bt_ 开头", lambda: _eq(ticket.startswith("bt_"), True))
    h.assert_that("票据格式合法", lambda: _eq(looks_like_bind_ticket(ticket), True))
    h.assert_that("claim 以 bc_ 开头", lambda: _eq(claim.startswith("bc_"), True))
    h.assert_that("claim 格式合法", lambda: _eq(looks_like_bind_claim(claim), True))
    h.assert_that(
        "票据长度足够（>= 40）", lambda: _eq(len(ticket) >= 40, True)
    )
    h.assert_that(
        "两次生成的票据不同", lambda: _eq(generate_bind_ticket() == ticket, False)
    )
    h.assert_that(
        "票据不会被误判为设备 Token / Owner Key",
        lambda: _eq(
            (looks_like_device_token(ticket), looks_like_owner_key(ticket)),
            (False, False),
        ),
    )
    h.assert_that(
        "claim 不会被误判为票据",
        lambda: _eq(looks_like_bind_ticket(claim), False),
    )
    h.assert_that(
        "哈希为 64 位十六进制", lambda: _eq(len(hash_token(ticket)), 64)
    )
    h.assert_that(
        "非法字符串不被接受",
        lambda: _eq(
            (looks_like_bind_ticket("bt_"), looks_like_bind_claim("ok_abc")),
            (False, False),
        ),
    )

    # ==================================================================
    h.section("[A2] 二维码链接构造")
    url = binding.build_bind_url(ticket, base_url="https://my-app.streamlit.app")
    h.assert_that(
        "链接使用 base_url",
        lambda: _eq(url.startswith("https://my-app.streamlit.app?"), True),
    )
    h.assert_that("链接携带票据参数", lambda: _eq(f"{binding.QUERY_PARAM}={ticket}" in url, True))
    h.assert_that("链接不含 dt_ 设备凭证", lambda: _eq("dt_" in url, False))
    h.assert_that("链接不含 ok_ Owner Key", lambda: _eq("ok_" in url, False))

    relative = binding.build_bind_url(ticket)
    h.assert_that(
        "未配置地址时返回相对路径",
        lambda: _eq(relative.startswith("?"), True),
    )

    h.assert_that(
        "localhost 地址手机打不开",
        lambda: _eq(binding.is_reachable_by_phone("http://localhost:8501/?x=1"), False),
    )
    h.assert_that(
        "127.0.0.1 打不开",
        lambda: _eq(binding.is_reachable_by_phone("http://127.0.0.1:8501/"), False),
    )
    h.assert_that(
        "局域网 IP 可以访问",
        lambda: _eq(binding.is_reachable_by_phone("http://192.168.1.10:8501/"), True),
    )
    h.assert_that(
        "公网 https 可以访问",
        lambda: _eq(binding.is_reachable_by_phone("https://x.streamlit.app/"), True),
    )
    h.assert_that(
        "相对路径判定为不可达",
        lambda: _eq(binding.is_reachable_by_phone("?bind_ticket=bt_x"), False),
    )

    # ==================================================================
    h.section("[A3] 票据参数解析")
    h.assert_that("合法票据原样返回", lambda: _eq(binding.extract_ticket(ticket), ticket))
    h.assert_that("带空格也能识别", lambda: _eq(binding.extract_ticket(f"  {ticket} "), ticket))
    h.assert_that("非法值返回 None", lambda: _eq(binding.extract_ticket("hacked"), None))
    h.assert_that("空值返回 None", lambda: _eq(binding.extract_ticket(""), None))
    h.assert_that("None 返回 None", lambda: _eq(binding.extract_ticket(None), None))

    # ==================================================================
    h.section("[A4] 剩余时间与格式化")
    now = datetime(2026, 12, 14, 3, 0, 0, tzinfo=timezone.utc)
    h.assert_that(
        "未来 300 秒",
        lambda: _eq(binding.remaining_seconds(now + timedelta(seconds=300), now=now), 300),
    )
    h.assert_that(
        "已过期返回 0",
        lambda: _eq(binding.remaining_seconds(now - timedelta(seconds=5), now=now), 0),
    )
    h.assert_that(
        "ISO 字符串可解析",
        lambda: _eq(
            binding.remaining_seconds((now + timedelta(seconds=90)).isoformat(), now=now),
            90,
        ),
    )
    h.assert_that(
        "无法解析返回 0",
        lambda: _eq(binding.remaining_seconds("not-a-date", now=now), 0),
    )
    h.assert_that("None 返回 0", lambda: _eq(binding.remaining_seconds(None, now=now), 0))
    h.assert_that("格式化 300 秒", lambda: _eq(binding.format_remaining(300), "05:00"))
    h.assert_that("格式化 59 秒", lambda: _eq(binding.format_remaining(59), "00:59"))
    h.assert_that("负数格式化为 00:00", lambda: _eq(binding.format_remaining(-3), "00:00"))

    # ==================================================================
    h.section("[A5] 二维码降级")
    png = generate_qr_png("https://example.streamlit.app?bind_ticket=bt_x")
    if png is None:
        h.assert_that("未安装 qrcode 时生成返回 None（可降级）", lambda: _eq(png, None))
        result = render_qr("https://example.streamlit.app?bind_ticket=bt_x")
        h.assert_that("降级结果 available=False", lambda: _eq(result.available, False))
        h.assert_that("降级仍保留原始链接", lambda: _eq(result.url.startswith("https://"), True))
        h.assert_that("降级给出可读原因", lambda: _eq(bool(result.reason), True))
    else:
        h.assert_that("已安装 qrcode 时生成 PNG", lambda: _eq(png[:8], b"\x89PNG\r\n\x1a\n"))

    relative_qr = render_qr("?bind_ticket=bt_x")
    h.assert_that("相对地址不生成二维码", lambda: _eq(relative_qr.available, False))
    empty_qr = render_qr("")
    h.assert_that("空地址不生成二维码", lambda: _eq(empty_qr.available, False))

    return h.summary()


def _eq(actual, expected) -> None:
    assert actual == expected, f"期望 {expected!r}，实际 {actual!r}"


if __name__ == "__main__":
    sys.exit(main())
