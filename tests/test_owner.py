"""第二阶段 · Owner 初始化与 Owner Key 测试。

运行：python -m tests.test_owner

覆盖：首次初始化、Owner Key 哈希存储、Key 校验、错误 Key、Key 轮换。
"""

from __future__ import annotations

import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from auth import owner_manager  # noqa: E402
from auth.tokens import (  # noqa: E402
    generate_owner_key,
    hash_token,
    looks_like_owner_key,
    mask_secret,
)
from config.settings import get_settings  # noqa: E402
from tests.harness import Harness, cleanup_owner, require_stage2_schema  # noqa: E402


def main() -> int:
    h = Harness("第二阶段 · Owner 初始化与 Owner Key")
    settings = get_settings()
    settings.assert_ready()

    if not require_stage2_schema():
        return 2

    created_owners: list[str] = []
    owner_id: str | None = None
    owner_key: str | None = None

    try:
        # ------------------------------------------------------------------
        h.section("[1/5] 首次初始化")
        existing = owner_manager.count_owners()
        print(f"       当前 owners 数量：{existing}")

        if existing == 0:
            bootstrap_key = settings.auth_bootstrap_key or None
            result = h.check(
                "bootstrap_owner() 在空库上创建 Owner",
                lambda: owner_manager.bootstrap_owner(bootstrap_key),
            )
            if result:
                owner_id = result["owner"]["owner_id"]
                owner_key = result["owner_key"]
                created_owners.append(owner_id)
                h.assert_that(
                    "返回的 owner_id 是 UUID 形式",
                    lambda: _assert_uuid(owner_id),
                )
                h.assert_that(
                    "返回的 Owner Key 格式合法（ok_ 前缀）",
                    lambda: _assert_true(looks_like_owner_key(owner_key)),
                )
                again = h.check(
                    "再次调用 bootstrap_owner() 不会重复创建",
                    lambda: owner_manager.bootstrap_owner(bootstrap_key),
                )
                h.assert_that("第二次返回 None", lambda: _assert_none(again))
        else:
            h.skip(
                "bootstrap_owner() 首次初始化",
                f"库中已有 {existing} 个 owner（可能是你的真实数据），跳过以免影响",
            )
            pair = h.check("直接创建测试 Owner", lambda: owner_manager.create_owner())
            if pair:
                owner, owner_key = pair
                owner_id = owner["owner_id"]
                created_owners.append(owner_id)

        if not owner_id or not owner_key:
            return h.summary()

        # ------------------------------------------------------------------
        h.section("[2/5] 数据库只存哈希")
        row = h.check("读取 owners 行", lambda: owner_manager.get_owner(owner_id))
        if row is not None:
            h.assert_that(
                "owner_key_hash 是 64 位十六进制",
                lambda: _assert_hash_len(row.get("owner_key_hash")),
            )
            h.assert_that(
                "库中不存在明文 Owner Key",
                lambda: _assert_true(row.get("owner_key_hash") != owner_key),
            )
            h.assert_that(
                "owner_key_hash == sha256(明文)",
                lambda: _assert_equal(row.get("owner_key_hash"), hash_token(owner_key)),
            )
            print(f"       Key 指纹：{mask_secret(owner_key)}")

        # ------------------------------------------------------------------
        h.section("[3/5] Owner Key 校验")
        found = h.check(
            "正确 Key 能定位到同一个 owner",
            lambda: owner_manager.verify_owner_key(owner_key),
        )
        if found is not None:
            h.assert_that(
                "返回的 owner_id 一致", lambda: _assert_equal(found["owner_id"], owner_id)
            )

        h.assert_that(
            "错误 Key 返回 None",
            lambda: _assert_none(owner_manager.verify_owner_key(generate_owner_key())),
        )
        h.assert_that(
            "格式非法的 Key 返回 None",
            lambda: _assert_none(owner_manager.verify_owner_key("not-a-key")),
        )
        h.assert_that(
            "空 Key 返回 None",
            lambda: _assert_none(owner_manager.verify_owner_key("")),
        )

        # ------------------------------------------------------------------
        h.section("[4/5] Owner Key 轮换")
        old_key = owner_key
        new_key = h.check("rotate_owner_key() 生成新 Key", lambda: owner_manager.rotate_owner_key(owner_id))
        if new_key:
            h.assert_that("新 Key 与旧 Key 不同", lambda: _assert_true(new_key != old_key))
            h.assert_that("新 Key 格式合法", lambda: _assert_true(looks_like_owner_key(new_key)))
            h.assert_that(
                "旧 Key 立即失效",
                lambda: _assert_none(owner_manager.verify_owner_key(old_key)),
            )
            h.assert_that(
                "新 Key 可用",
                lambda: _assert_true(owner_manager.verify_owner_key(new_key) is not None),
            )
            owner_key = new_key

    finally:
        # ------------------------------------------------------------------
        h.section("[5/5] 清理")
        h.check("删除测试 Owner", lambda: _cleanup(created_owners))

    return h.summary()


# ---------------------------------------------------------------------------
# 断言辅助
# ---------------------------------------------------------------------------
def _assert_true(value: object) -> None:
    assert bool(value), f"期望 True，实际 {value!r}"


def _assert_none(value: object) -> None:
    assert value is None, f"期望 None，实际 {value!r}"


def _assert_equal(actual: object, expected: object) -> None:
    assert actual == expected, f"期望 {expected!r}，实际 {actual!r}"


def _assert_uuid(value: str) -> None:
    import uuid

    uuid.UUID(str(value))


def _assert_hash_len(value: object) -> None:
    text = str(value or "")
    assert len(text) == 64, f"哈希长度应为 64，实际 {len(text)}"
    assert all(c in "0123456789abcdef" for c in text), "哈希必须是十六进制"


def _cleanup(owner_ids: list[str]) -> None:
    for owner_id in owner_ids:
        cleanup_owner(owner_id)
        assert owner_manager.get_owner(owner_id) is None, "owner 未被清理"


if __name__ == "__main__":
    sys.exit(main())
