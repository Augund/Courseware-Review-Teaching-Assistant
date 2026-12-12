"""第二阶段 · 设备撤销测试。

运行：python -m tests.test_device_revocation

对应验收场景：
  测试 6 撤销手机 Token 后，手机不能再读取数据
  附加  撤销幂等、跨 owner 撤销被拒、撤销后重新绑定、解绑当前设备
"""

from __future__ import annotations

import sys
import uuid
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from auth import device_auth, owner_manager  # noqa: E402
from auth.guards import require_session  # noqa: E402
from auth.models import DeviceRevokedError, InvalidDeviceTokenError  # noqa: E402
from database import chat_repository, device_repository  # noqa: E402
from database.supabase_client import NotFoundError  # noqa: E402
from tests.harness import Harness, cleanup_owner, require_stage2_schema  # noqa: E402


def main() -> int:
    h = Harness("第二阶段 · 设备撤销")
    if not require_stage2_schema():
        return 2

    pair_a = h.check("创建 Owner A", lambda: owner_manager.create_owner())
    pair_b = h.check("创建 Owner B", lambda: owner_manager.create_owner())
    if pair_a is None or pair_b is None:
        return h.summary()

    owner_a, key_a = pair_a
    owner_b, key_b = pair_b
    owner_a_id = owner_a["owner_id"]
    owner_b_id = owner_b["owner_id"]

    try:
        laptop = h.check("A 绑定笔记本", lambda: device_auth.bind_device(key_a, "Laptop"))
        phone = h.check("A 绑定手机", lambda: device_auth.bind_device(key_a, "Phone"))
        tablet = h.check("A 绑定平板", lambda: device_auth.bind_device(key_a, "Tablet"))
        pc_b = h.check("B 绑定自己的电脑", lambda: device_auth.bind_device(key_b, "B-PC"))
        if not all([laptop, phone, tablet, pc_b]):
            return h.summary()

        ctx_laptop = h.check(
            "笔记本身份解析成功", lambda: device_auth.verify_device(laptop.device_token)
        )
        ctx_b = h.check("B 身份解析成功", lambda: device_auth.verify_device(pc_b.device_token))
        if ctx_laptop is None or ctx_b is None:
            return h.summary()

        session = chat_repository.create_session(owner_a_id, title="撤销测试会话")

        # ------------------------------------------------------------------
        h.section("[测试 6] 撤销手机")
        h.check(
            "笔记本撤销手机设备",
            lambda: device_auth.revoke_device(ctx_laptop, phone.device_id),
        )
        h.expect(
            "手机 Token 立刻失效（DeviceRevokedError）",
            lambda: device_auth.verify_device(phone.device_token),
            DeviceRevokedError,
        )
        h.expect(
            "手机无法再读取会话（归属校验失败）",
            lambda: require_session(session["id"], device_auth.verify_device(phone.device_token)),
            DeviceRevokedError,
        )
        h.check(
            "笔记本不受影响",
            lambda: _assert_ok(device_auth.verify_device(laptop.device_token)),
        )
        h.check(
            "平板不受影响",
            lambda: _assert_ok(device_auth.verify_device(tablet.device_token)),
        )
        h.check(
            "笔记本仍能读取会话",
            lambda: require_session(session["id"], ctx_laptop),
        )

        revoked_row = h.check(
            "设备列表能看到 revoked_at",
            lambda: _find_device(owner_a_id, phone.device_id),
        )
        if revoked_row is not None:
            h.assert_that(
                "revoked_at 已写入",
                lambda: _assert_true(bool(revoked_row.get("revoked_at"))),
            )

        # ------------------------------------------------------------------
        h.section("[附加] 撤销的幂等与边界")
        h.check(
            "重复撤销同一设备不报错",
            lambda: device_auth.revoke_device(ctx_laptop, phone.device_id),
        )
        h.expect(
            "撤销不存在的设备被拒绝",
            lambda: device_auth.revoke_device(ctx_laptop, str(uuid.uuid4())),
            NotFoundError,
        )
        h.expect(
            "B 无法撤销 A 的设备",
            lambda: device_auth.revoke_device(ctx_b, laptop.device_id),
            NotFoundError,
        )
        h.check(
            "越权撤销后 A 的笔记本仍然有效",
            lambda: _assert_ok(device_auth.verify_device(laptop.device_token)),
        )

        # ------------------------------------------------------------------
        h.section("[附加] 撤销后重新绑定")
        rebind = h.check(
            "被撤销的手机用 Owner Key 重新绑定成功",
            lambda: device_auth.bind_device(key_a, "Phone (re-bound)"),
        )
        if rebind is not None:
            h.assert_that(
                "重新绑定生成新的 device_id",
                lambda: _assert_true(rebind.device_id != phone.device_id),
            )
            h.expect(
                "旧 Token 仍然无效",
                lambda: device_auth.verify_device(phone.device_token),
                DeviceRevokedError,
            )
            h.check(
                "新 Token 可用",
                lambda: _assert_ok(device_auth.verify_device(rebind.device_token)),
            )

        # ------------------------------------------------------------------
        h.section("[附加] 解绑当前设备")
        ctx_new_phone = device_auth.verify_device(rebind.device_token)
        h.check(
            "解绑当前设备",
            lambda: _assert_true(device_auth.unbind_current_device(ctx_new_phone)),
        )
        h.expect(
            "解绑后该设备 Token 失效",
            lambda: device_auth.verify_device(rebind.device_token),
            DeviceRevokedError,
        )

        # ------------------------------------------------------------------
        h.section("[附加] 无效 Token")
        h.expect(
            "随机字符串 Token 被拒绝",
            lambda: device_auth.verify_device("dt_" + "a" * 43),
            InvalidDeviceTokenError,
        )
        h.expect(
            "格式错误的 Token 被拒绝",
            lambda: device_auth.verify_device("abc"),
            InvalidDeviceTokenError,
        )

        # ------------------------------------------------------------------
        h.section("[附加] 批量撤销")
        count = h.check(
            "revoke_all_devices 撤销剩余设备",
            lambda: device_repository.revoke_all_devices(owner_a_id),
        )
        if count is not None:
            h.assert_that("至少撤销了 1 台", lambda: _assert_true(count >= 1))
            h.expect(
                "笔记本也随之下线",
                lambda: device_auth.verify_device(laptop.device_token),
                DeviceRevokedError,
            )

    finally:
        h.section("[清理]")
        h.check("清理 Owner A", lambda: _cleanup(owner_a_id))
        h.check("清理 Owner B", lambda: _cleanup(owner_b_id))

    return h.summary()


# ---------------------------------------------------------------------------
# 断言辅助
# ---------------------------------------------------------------------------
def _assert_true(value: object) -> None:
    assert bool(value), f"期望 True，实际 {value!r}"


def _assert_ok(ctx: object) -> None:
    assert ctx is not None, "期望有效的 OwnerContext"


def _find_device(owner_id: str, device_id: str) -> dict | None:
    for row in device_repository.list_devices(owner_id):
        if row["id"] == device_id:
            return row
    return None


def _cleanup(owner_id: str) -> None:
    cleanup_owner(owner_id)
    assert owner_manager.get_owner(owner_id) is None, "owner 未被清理"


if __name__ == "__main__":
    sys.exit(main())
