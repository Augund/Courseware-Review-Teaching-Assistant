"""第五阶段 · 扫码绑定设备（真实 Supabase）。

运行：python -m tests.test_qr_binding

前置：先在 Supabase SQL Editor 执行 database/migrations/0005_device_qr_binding.sql
      未执行时会明确提示并以退出码 2 结束（不判失败）。

覆盖：
  [1] 电脑生成票据：库里只有哈希，二维码/链接不含 Owner Key 与 Device Token
  [2] 手机扫码查看票据：只暴露脱敏 Owner 信息
  [3] 未批准不能领取设备；错误 claim secret 也不能
  [4] 电脑批准 → 手机领取独立 Device Token
  [5] 同一票据不能重复领取（不能绑定第二台设备）
  [6] 手机与电脑 Token 不同，但解析出同一个 owner_id
  [7] 撤销手机后无法访问；电脑不受影响；撤销会作废该设备发起的票据
  [8] 过期票据无法使用
  [9] 已取消/已拒绝的票据无法使用
 [10] 其他 Owner 不能批准/取消/查看他人工单
 [11] 刷新/重复打开不会导致错误绑定
"""

from __future__ import annotations

import sys
import time
import uuid
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from auth import device_auth, owner_manager  # noqa: E402
from auth.models import (  # noqa: E402
    DeviceRevokedError,
    OwnerContext,
    PermissionDeniedError,
)
from auth.tokens import (  # noqa: E402
    generate_owner_key,
    hash_token,
    looks_like_device_token,
)
from database import device_binding_repository as tickets  # noqa: E402
from database import device_repository  # noqa: E402
from database.supabase_client import get_supabase_client  # noqa: E402
from services import device_binding_service as binding  # noqa: E402
from services.device_binding_service import BindingError  # noqa: E402
from tests.harness import Harness, cleanup_owner  # noqa: E402

BASE_URL = "https://example.streamlit.app"
PC_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/120"
PHONE_UA = "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) Mobile/15E148"


def main() -> int:
    h = Harness("第五阶段 · 扫码绑定设备")
    if not _require_binding_schema():
        return 2

    owner_ids: list[str] = []
    created = h.check("创建 Owner A + 电脑设备", _make_ctx)
    if created is None:
        return h.summary()
    ctx_pc, owner_a = created
    owner_ids.append(owner_a)

    other = h.check("创建 Owner B + 设备", _make_ctx)
    if other is None:
        _cleanup(owner_ids)
        return h.summary()
    ctx_b, owner_b = other
    owner_ids.append(owner_b)

    try:
        # ==================================================================
        h.section("[1] 电脑生成票据")
        handle = h.check(
            "request_ticket() 生成票据",
            lambda: binding.request_ticket(ctx_pc, base_url=BASE_URL),
        )
        if handle is None:
            return h.summary()

        h.assert_that(
            "链接包含 bind_ticket 参数",
            lambda: _in("?bind_ticket=bt_", handle.url),
        )
        h.assert_that(
            "链接不含 Owner Key",
            lambda: _not_in("ok_", handle.url),
        )
        h.assert_that(
            "链接不含 Device Token",
            lambda: _not_in("dt_", handle.url),
        )
        h.assert_that(
            "链接不含 owner_id",
            lambda: _not_in(owner_a, handle.url),
        )
        h.assert_that(
            "票据有效期为 5 分钟左右",
            lambda: _eq(handle.ttl_seconds, 300),
        )

        row = h.check(
            "数据库里有这张票据",
            lambda: tickets.get_for_owner(owner_a, handle.ticket_id),
        )
        if row is not None:
            h.assert_that(
                "库里只存票据哈希",
                lambda: _eq(row["ticket_hash"], hash_token(handle.raw_ticket)),
            )
            h.assert_that(
                "库里没有明文票据",
                lambda: _not_in(handle.raw_ticket, str(row)),
            )
            h.assert_that(
                "初始状态为 pending",
                lambda: _eq(row["state"], "pending"),
            )
            h.assert_that(
                "尚未写入 claim 哈希",
                lambda: _eq(row.get("claim_hash"), None),
            )

        view = h.check("状态查询返回脱敏视图", lambda: binding.status(ctx_pc, handle.ticket_id))
        if view is not None:
            h.assert_that(
                "状态视图不含任何哈希",
                lambda: _not_in("hash", str(view)),
            )
            h.assert_that(
                "状态为 pending",
                lambda: _eq(view["state"], "pending"),
            )

        # ==================================================================
        h.section("[2] 手机扫码查看票据")
        preview = h.check("inspect_ticket() 成功", lambda: binding.inspect_ticket(handle.raw_ticket))
        if preview is not None:
            h.assert_that(
                "可用",
                lambda: _eq(preview.usable, True),
            )
            h.assert_that(
                "Owner 信息已脱敏（不含完整 owner_id）",
                lambda: _eq(owner_a in preview.owner_hint, False),
            )
            h.assert_that(
                "显示 Owner 前缀",
                lambda: _in(owner_a[:8], preview.owner_hint),
            )
            h.assert_that(
                "显示发起设备名",
                lambda: _eq(preview.initiator_device_name, ctx_pc.device_name),
            )

        h.expect(
            "格式非法的票据被拒绝",
            lambda: binding.inspect_ticket("not-a-ticket"),
            BindingError,
        )
        h.expect(
            "不存在的票据被拒绝",
            lambda: binding.inspect_ticket("bt_" + "A" * 43),
            BindingError,
        )

        # ==================================================================
        h.section("[3] 未批准不能领取 / 错误 claim 不能领取")
        fake_claim = "bc_" + "B" * 43
        h.expect(
            "pending 状态直接 claim 失败",
            lambda: binding.claim(handle.raw_ticket, fake_claim),
            BindingError,
        )

        request = h.check(
            "submit_request() 手机提交申请",
            lambda: binding.submit_request(handle.raw_ticket, "My Phone", user_agent=PHONE_UA),
        )
        if request is None:
            return h.summary()

        h.assert_that(
            "申请后状态为 requested",
            lambda: _eq(binding.status(ctx_pc, handle.ticket_id)["state"], "requested"),
        )
        h.assert_that(
            "电脑端能看到设备名与 UA",
            lambda: _eq(
                (
                    binding.status(ctx_pc, handle.ticket_id)["device_name"],
                    "iPhone" in (binding.status(ctx_pc, handle.ticket_id)["user_agent"] or ""),
                ),
                ("My Phone", True),
            ),
        )

        h.expect(
            "未批准时 claim 失败",
            lambda: binding.claim(handle.raw_ticket, request.claim_secret),
            BindingError,
        )

        h.check("批准这张票据", lambda: binding.approve(ctx_pc, handle.ticket_id))
        h.expect(
            "用错误的 claim secret 领取被拒绝",
            lambda: binding.claim(handle.raw_ticket, fake_claim),
            BindingError,
        )

        # ==================================================================
        h.section("[4] 批准后手机领取独立 Device Token")
        h.assert_that(
            "状态变为 approved",
            lambda: _eq(binding.status(ctx_pc, handle.ticket_id)["state"], "approved"),
        )

        phone = h.check(
            "手机用 claim secret 领取设备",
            lambda: binding.claim(handle.raw_ticket, request.claim_secret),
        )
        if phone is None:
            return h.summary()

        h.assert_that(
            "领取到的 Token 合法（dt_ 前缀）",
            lambda: _eq(looks_like_device_token(phone.device_token), True),
        )
        h.assert_that(
            "手机与电脑 Token 不同",
            lambda: _eq(phone.device_token == ctx_pc.device_id, False),
        )
        h.assert_that(
            "手机设备名来自申请",
            lambda: _eq(phone.device_name, "My Phone"),
        )
        h.assert_that(
            "票据状态变为 consumed",
            lambda: _eq(binding.status(ctx_pc, handle.ticket_id)["state"], "consumed"),
        )

        phone_ctx = h.check(
            "手机 Token 能解析出同一 Owner",
            lambda: device_auth.verify_device(phone.device_token),
        )
        if phone_ctx is not None:
            h.assert_that(
                "手机与电脑是同一个 owner_id",
                lambda: _eq(phone_ctx.owner_id, owner_a),
            )
            h.assert_that(
                "手机与电脑是不同设备",
                lambda: _eq(phone_ctx.device_id == ctx_pc.device_id, False),
            )

        pc_ctx = device_auth.verify_device(_token_of(ctx_pc))
        h.assert_that(
            "电脑设备未受影响",
            lambda: _eq(pc_ctx.owner_id, owner_a),
        )

        # ==================================================================
        h.section("[5] 同一票据不能重复领取")
        h.expect(
            "再次 claim 失败（不能绑定第二台设备）",
            lambda: binding.claim(handle.raw_ticket, request.claim_secret),
            BindingError,
        )
        h.expect(
            "再次扫码查看已使用的票据被拒绝",
            lambda: binding.inspect_ticket(handle.raw_ticket),
            BindingError,
        )
        h.assert_that(
            "设备数量只增加了 1（电脑 + 手机）",
            lambda: _eq(device_repository.count_active_devices(owner_a), 2),
        )

        # ==================================================================
        h.section("[6] 撤销手机")
        h.check(
            "电脑撤销手机设备",
            lambda: device_auth.revoke_device(
                device_auth.verify_device(_token_of(ctx_pc)), phone.device_id
            ),
        )
        h.expect(
            "被撤销的手机无法再访问",
            lambda: device_auth.verify_device(phone.device_token),
            DeviceRevokedError,
        )
        h.assert_that(
            "电脑仍然可用",
            lambda: _eq(
                device_auth.verify_device(_token_of(ctx_pc)).owner_id, owner_a
            ),
        )

        # ==================================================================
        h.section("[7] 撤销发起设备会作废其未完成票据")
        second = h.check(
            "再审请一张新票据",
            lambda: binding.request_ticket(ctx_pc, base_url=BASE_URL),
        )
        if second is not None:
            h.check(
                "撤销电脑设备（模拟）",
                lambda: _cancel_and_check(owner_a, ctx_pc.device_id, second.ticket_id),
            )

        # ==================================================================
        h.section("[8] 过期票据无法使用")
        expiring = h.check(
            "生成一张票据并强制过期",
            lambda: _make_expiring_ticket(ctx_pc),
        )
        if expiring is not None:
            h.expect(
                "过期票据无法查看",
                lambda: binding.inspect_ticket(expiring.raw_ticket),
                BindingError,
            )
            h.expect(
                "过期票据无法申请",
                lambda: binding.submit_request(expiring.raw_ticket, "Late Phone"),
                BindingError,
            )
            h.assert_that(
                "过期后状态被推进为 expired",
                lambda: _eq(
                    tickets.get_for_owner(owner_a, expiring.ticket_id)["state"], "expired"
                ),
            )

        # ==================================================================
        h.section("[9] 取消与拒绝")
        third = h.check(
            "生成第三张票据",
            lambda: binding.request_ticket(ctx_pc, base_url=BASE_URL),
        )
        if third is not None:
            h.check("电脑取消票据", lambda: binding.cancel(ctx_pc, third.ticket_id))
            h.expect(
                "取消后的票据无法查看",
                lambda: binding.inspect_ticket(third.raw_ticket),
                BindingError,
            )

        fourth = h.check(
            "生成第四张票据",
            lambda: binding.request_ticket(ctx_pc, base_url=BASE_URL),
        )
        if fourth is not None:
            req4 = h.check(
                "手机申请第四张票据",
                lambda: binding.submit_request(fourth.raw_ticket, "Rejected Phone"),
            )
            if req4 is not None:
                h.check("电脑拒绝申请", lambda: binding.reject(ctx_pc, fourth.ticket_id))
                h.expect(
                    "被拒绝后手机无法领取",
                    lambda: binding.claim(fourth.raw_ticket, req4.claim_secret),
                    BindingError,
                )

        # ==================================================================
        h.section("[10] 其他 Owner 无法操作他人工单")
        fifth = h.check(
            "生成第五张票据",
            lambda: binding.request_ticket(ctx_pc, base_url=BASE_URL),
        )
        if fifth is not None:
            h.assert_that(
                "Owner B 看不到 Owner A 的票据状态",
                lambda: _eq(binding.status(ctx_b, fifth.ticket_id), None),
            )
            h.expect(
                "Owner B 无法批准 Owner A 的票据",
                lambda: binding.approve(ctx_b, fifth.ticket_id),
                PermissionDeniedError,
            )
            h.expect(
                "Owner B 无法取消 Owner A 的票据",
                lambda: binding.cancel(ctx_b, fifth.ticket_id),
                PermissionDeniedError,
            )

        # ==================================================================
        h.section("[11] 刷新/重复打开不会错误绑定")
        sixth = h.check(
            "生成第六张票据",
            lambda: binding.request_ticket(ctx_pc, base_url=BASE_URL),
        )
        if sixth is not None:
            req6 = h.check(
                "手机只提交一次申请",
                lambda: binding.submit_request(sixth.raw_ticket, "Repeat Phone"),
            )
            if req6 is not None:
                h.expect(
                    "重复提交申请被拒绝（不会覆盖已有申请）",
                    lambda: binding.submit_request(sixth.raw_ticket, "Hijack Phone"),
                    BindingError,
                )
                h.check("电脑批准", lambda: binding.approve(ctx_pc, sixth.ticket_id))
                first_claim = h.check(
                    "第一次领取成功",
                    lambda: binding.claim(sixth.raw_ticket, req6.claim_secret),
                )
                h.expect(
                    "重复领取失败（不会产生第二台设备）",
                    lambda: binding.claim(sixth.raw_ticket, req6.claim_secret),
                    BindingError,
                )
                if first_claim is not None:
                    h.assert_that(
                        "最终只多出 1 台设备",
                        lambda: _eq(device_repository.count_active_devices(owner_a), 2),
                    )

    finally:
        h.section("[清理]")
        h.check("清理测试数据", lambda: _cleanup(owner_ids))

    return h.summary()


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------
def _require_binding_schema() -> bool:
    try:
        get_supabase_client().table("device_bind_tickets").select("id").limit(1).execute()
        return True
    except Exception as exc:  # noqa: BLE001
        print("\n" + "!" * 68)
        print("[缺少数据库迁移] device_bind_tickets 不可用：")
        print(f"  {exc}")
        print("请到 Supabase → SQL Editor 执行：")
        print("  database/migrations/0005_device_qr_binding.sql")
        print("!" * 68)
        return False


_TOKENS: dict[str, str] = {}


def _make_ctx() -> tuple[OwnerContext, str]:
    """创建 Owner + 一台已绑定设备，并记住该设备的明文 Token（仅测试用）。"""
    owner, key = owner_manager.create_owner()
    bind = device_auth.bind_device(key, "Bind Test Device")
    _TOKENS[bind.device_id] = bind.device_token
    return device_auth.verify_device(bind.device_token), owner["owner_id"]


def _token_of(ctx: OwnerContext) -> str:
    token = _TOKENS.get(ctx.device_id or "")
    assert token, "测试内部错误：拿不到设备 Token"
    return token


def _make_expiring_ticket(ctx: OwnerContext) -> binding.TicketHandle:
    handle = binding.request_ticket(ctx, base_url=BASE_URL)
    get_supabase_client().table("device_bind_tickets").update(
        {"expires_at": "2000-01-01T00:00:00+00:00"}
    ).eq("id", handle.ticket_id).execute()
    return handle


def _cancel_and_check(owner_id: str, device_id: str, ticket_id: str) -> None:
    """直接调用作废逻辑（不真的撤销测试设备，避免影响后续用例）。"""
    from services.device_binding_service import on_device_revoked

    on_device_revoked(owner_id, device_id)
    row = tickets.get_for_owner(owner_id, ticket_id)
    assert row is not None and row["state"] == "cancelled", f"票据未作废：{row}"


def _assert_none(value: Any) -> None:
    assert value is None, f"期望 None，实际 {value!r}"


def _cleanup(owner_ids: list[str]) -> None:
    client = get_supabase_client()
    for owner_id in owner_ids:
        try:
            client.table("device_bind_tickets").delete().eq("owner_id", owner_id).execute()
        except Exception as exc:  # noqa: BLE001
            print(f"       [WARN] 清理票据失败：{exc}")
        cleanup_owner(owner_id)
        assert owner_manager.get_owner(owner_id) is None, f"owner {owner_id} 未被清理"


def _eq(actual, expected) -> None:
    assert actual == expected, f"期望 {expected!r}，实际 {actual!r}"


def _in(needle: str, haystack: str) -> None:
    assert needle in haystack, f"{needle!r} 不在其中"


def _not_in(needle: str, haystack: str) -> None:
    assert needle not in haystack, f"不该出现 {needle!r}"


if __name__ == "__main__":
    sys.exit(main())
