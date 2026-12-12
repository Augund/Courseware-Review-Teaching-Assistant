"""第二阶段 · 设备绑定与跨设备共享测试。

运行：python -m tests.test_device_binding

对应验收场景：
  测试 1 电脑首次绑定
  测试 2 手机首次绑定（同一 Owner Key）
  测试 3 两台设备得到完全相同的 owner_id
  测试 4 电脑创建会话，手机可读
  测试 5 手机写入消息，电脑可读
  测试 7 错误 Owner Key 绑定失败
  测试 9 刷新后仍能识别（重新用同一 Token 解析）
  测试 10 数据库不存在明文设备 Token
"""

from __future__ import annotations

import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from auth import device_auth, owner_manager  # noqa: E402
from auth.guards import require_session  # noqa: E402
from auth.models import InvalidOwnerKeyError  # noqa: E402
from auth.tokens import generate_owner_key, looks_like_device_token  # noqa: E402
from database import chat_repository, device_repository  # noqa: E402
from database.supabase_client import ValidationError  # noqa: E402
from tests.harness import Harness, cleanup_owner, require_stage2_schema  # noqa: E402

PC_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/120"
PHONE_UA = "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) Mobile/15E148"


def main() -> int:
    h = Harness("第二阶段 · 设备绑定与跨设备共享")
    if not require_stage2_schema():
        return 2

    pair = h.check("创建测试 Owner", lambda: owner_manager.create_owner())
    if pair is None:
        return h.summary()

    owner, owner_key = pair
    owner_id = owner["owner_id"]

    try:
        # ------------------------------------------------------------------
        h.section("[测试 1] 电脑首次绑定")
        pc = h.check(
            "电脑输入 Owner Key 绑定成功",
            lambda: device_auth.bind_device(owner_key, "My Laptop", user_agent=PC_UA),
        )

        # ------------------------------------------------------------------
        h.section("[测试 2] 手机首次绑定（同一个 Owner Key）")
        phone = h.check(
            "手机输入同一个 Owner Key 绑定成功",
            lambda: device_auth.bind_device(owner_key, "My Phone", user_agent=PHONE_UA),
        )

        if pc is None or phone is None:
            return h.summary()

        # ------------------------------------------------------------------
        h.section("[测试 3] 统一 Owner ID")
        h.assert_that(
            "电脑与手机的 owner_id 完全相同",
            lambda: _assert_equal(pc.owner_id, phone.owner_id),
        )
        h.assert_that(
            "owner_id 等于初始化时的 owner",
            lambda: _assert_equal(pc.owner_id, owner_id),
        )
        h.assert_that(
            "两台设备有不同的 device_id",
            lambda: _assert_true(pc.device_id != phone.device_id),
        )
        h.assert_that(
            "两台设备有不同 Token",
            lambda: _assert_true(pc.device_token != phone.device_token),
        )

        rows = h.check("devices 表可读到两台设备", lambda: device_repository.list_devices(owner_id))
        if rows is not None:
            h.assert_that("设备数量为 2", lambda: _assert_equal(len(rows), 2))
            names = sorted(row["device_name"] for row in rows)
            h.assert_that(
                "设备名称正确保存",
                lambda: _assert_equal(names, ["My Laptop", "My Phone"]),
            )
            h.assert_that(
                "User-Agent 已保存",
                lambda: _assert_true(any((row.get("user_agent") or "").startswith("Mozilla") for row in rows)),
            )
            h.assert_that(
                "列表不包含明文 Token",
                lambda: _assert_no_plaintext(rows, [pc.device_token, phone.device_token]),
            )

        # ------------------------------------------------------------------
        h.section("[测试 4] 电脑创建会话，手机可读")
        session = h.check(
            "电脑创建复习会话",
            lambda: chat_repository.create_session(owner_id, title="来自电脑的会话"),
        )
        phone_ctx = h.check(
            "手机用设备 Token 解析身份",
            lambda: device_auth.verify_device(phone.device_token),
        )
        if session and phone_ctx:
            h.check(
                "手机通过归属校验读取会话",
                lambda: require_session(session["id"], phone_ctx),
            )
            h.check(
                "手机在会话列表中看到电脑创建的会话",
                lambda: _assert_session_visible(session["id"], phone_ctx.owner_id),
            )

        # ------------------------------------------------------------------
        h.section("[测试 5] 手机写入消息，电脑可读")
        if session and phone_ctx:
            h.check(
                "手机保存一条消息",
                lambda: chat_repository.save_message(
                    phone_ctx.owner_id, session["id"], "user", "这是我手机提交的答案"
                ),
            )
            pc_ctx = h.check(
                "电脑用设备 Token 解析身份",
                lambda: device_auth.verify_device(pc.device_token),
            )
            if pc_ctx:
                h.check(
                    "电脑读到手机写入的消息",
                    lambda: _assert_message_visible(session["id"], pc_ctx.owner_id, "手机提交"),
                )

        # ------------------------------------------------------------------
        h.section("[测试 9] 刷新恢复（用同一 Token 重新解析）")
        again = h.check(
            "电脑刷新后用 Cookie 里的 Token 仍能识别",
            lambda: device_auth.verify_device(pc.device_token),
        )
        if again is not None:
            h.assert_that(
                "刷新前后是同一台设备",
                lambda: _assert_equal(again.device_id, pc.device_id),
            )
            h.assert_that(
                "刷新前后是同一个 owner",
                lambda: _assert_equal(again.owner_id, owner_id),
            )

        # ------------------------------------------------------------------
        h.section("[测试 7] 错误 Owner Key")
        h.expect(
            "错误 Key 绑定失败",
            lambda: device_auth.bind_device(generate_owner_key(), "Evil Phone"),
            InvalidOwnerKeyError,
        )
        h.expect(
            "格式非法的 Key 绑定失败",
            lambda: device_auth.bind_device("123456", "Evil Phone"),
            InvalidOwnerKeyError,
        )
        h.expect(
            "空 Key 绑定失败",
            lambda: device_auth.bind_device("", "Evil Phone"),
            InvalidOwnerKeyError,
        )
        h.expect(
            "空设备名被拒绝",
            lambda: device_auth.bind_device(owner_key, "   "),
            ValidationError,
        )
        h.expect(
            "超长设备名被拒绝",
            lambda: device_auth.bind_device(owner_key, "x" * 101),
            ValidationError,
        )

        # ------------------------------------------------------------------
        h.section("[测试 10] Token 安全")
        h.assert_that(
            "设备 Token 格式合法（dt_ 前缀）",
            lambda: _assert_true(looks_like_device_token(pc.device_token)),
        )
        h.assert_that(
            "Token 长度足够（>= 40 字符）",
            lambda: _assert_true(len(pc.device_token) >= 40),
        )
        fresh = device_repository.list_devices(owner_id)
        h.assert_that(
            "整表扫描不存在明文 Token",
            lambda: _assert_no_plaintext(fresh, [pc.device_token, phone.device_token]),
        )
        h.assert_that(
            "所有 device_token_hash 都是 64 位十六进制",
            lambda: _assert_all_hashes(fresh),
        )

        # ------------------------------------------------------------------
        h.section("[附加] 设备列表脱敏")
        devices_view = h.check(
            "get_bound_devices() 返回脱敏视图",
            lambda: device_auth.get_bound_devices(
                device_auth.verify_device(pc.device_token)
            ),
        )
        if devices_view is not None:
            h.assert_that(
                "视图中没有 device_token_hash 字段",
                lambda: _assert_true(all("device_token_hash" not in d for d in devices_view)),
            )

    finally:
        h.section("[清理]")
        h.check("删除测试数据", lambda: _cleanup(owner_id))

    return h.summary()


# ---------------------------------------------------------------------------
# 断言辅助
# ---------------------------------------------------------------------------
def _assert_true(value: object) -> None:
    assert bool(value), f"期望 True，实际 {value!r}"


def _assert_equal(actual: object, expected: object) -> None:
    assert actual == expected, f"期望 {expected!r}，实际 {actual!r}"


def _assert_no_plaintext(rows: list[dict], tokens: list[str]) -> None:
    for row in rows:
        serialized = str(row)
        for token in tokens:
            assert token not in serialized, "数据库行里出现了明文 Token！"
        assert row.get("device_token_hash") not in tokens, "哈希字段竟然是明文 Token"


def _assert_all_hashes(rows: list[dict]) -> None:
    for row in rows:
        value = str(row.get("device_token_hash") or "")
        assert len(value) == 64, f"哈希长度错误：{len(value)}"
        assert all(c in "0123456789abcdef" for c in value), "哈希含非十六进制字符"


def _assert_session_visible(session_id: str, owner_id: str) -> None:
    sessions = chat_repository.get_sessions(owner_id, limit=50)
    assert any(s["id"] == session_id for s in sessions), "会话未出现在列表中"


def _assert_message_visible(session_id: str, owner_id: str, keyword: str) -> None:
    messages = chat_repository.get_messages(session_id, owner_id, limit=50)
    assert any(keyword in m["content"] for m in messages), f"未读到包含 {keyword!r} 的消息"


def _cleanup(owner_id: str) -> None:
    cleanup_owner(owner_id)
    assert owner_manager.get_owner(owner_id) is None, "owner 未被清理"


if __name__ == "__main__":
    sys.exit(main())
