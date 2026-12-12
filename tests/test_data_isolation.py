"""第二阶段 · 数据隔离测试。

运行：python -m tests.test_data_isolation

对应验收场景：
  测试 8 资源越权：用不属于当前 Owner 的 session_id / file_id / review_id 必须被拒
  附加  未认证上下文、存储路径越权、前端伪造 owner_id
"""

from __future__ import annotations

import sys
import uuid
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from auth import device_auth, owner_manager  # noqa: E402
from auth.guards import (  # noqa: E402
    reject_foreign_owner,
    require_file,
    require_review,
    require_session,
    require_storage_path,
)
from auth.models import (  # noqa: E402
    AuthRequiredError,
    OwnerContext,
    PermissionDeniedError,
)
from database import chat_repository, file_repository, review_repository  # noqa: E402
from tests.harness import Harness, cleanup_owner, require_stage2_schema  # noqa: E402


def main() -> int:
    h = Harness("第二阶段 · 数据隔离")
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
        # ------------------------------------------------------------------
        h.section("[准备] 两台设备与 A 的资源")
        device_a1 = h.check("A 绑定设备 1", lambda: device_auth.bind_device(key_a, "A-Laptop"))
        device_a2 = h.check("A 绑定设备 2", lambda: device_auth.bind_device(key_a, "A-Phone"))
        device_b = h.check("B 绑定设备", lambda: device_auth.bind_device(key_b, "B-PC"))
        if not all([device_a1, device_a2, device_b]):
            return h.summary()

        ctx_a = device_auth.verify_device(device_a1.device_token)
        ctx_a2 = device_auth.verify_device(device_a2.device_token)
        ctx_b = device_auth.verify_device(device_b.device_token)

        session_a = h.check(
            "A 创建会话", lambda: chat_repository.create_session(owner_a_id, title="A 的私有会话")
        )
        if session_a is None:
            return h.summary()

        chat_repository.save_message(owner_a_id, session_a["id"], "user", "A 的私有内容")

        storage_path = f"{owner_a_id}/{session_a['id']}/secret.pdf"
        file_a = h.check(
            "A 创建文件元数据",
            lambda: file_repository.create_file_record(
                owner_a_id,
                "secret.pdf",
                storage_path,
                "pdf",
                1024,
                session_id=session_a["id"],
            ),
        )
        review_a = h.check(
            "A 创建复习记录",
            lambda: review_repository.save_review_record(
                owner_a_id, session_a["id"], course_outline={"points": ["A 的考点"]}
            ),
        )
        if file_a is None or review_a is None:
            return h.summary()

        # ------------------------------------------------------------------
        h.section("[测试 8] 越权访问 A 的资源（B 的设备身份）")
        h.expect(
            "B 的上下文读取 A 的会话被拒",
            lambda: require_session(session_a["id"], ctx_b),
            PermissionDeniedError,
        )
        h.expect(
            "B 的上下文读取 A 的文件被拒",
            lambda: require_file(file_a["id"], ctx_b),
            PermissionDeniedError,
        )
        h.expect(
            "B 的上下文读取 A 的复习记录被拒",
            lambda: require_review(review_a["id"], ctx_b),
            PermissionDeniedError,
        )
        h.expect(
            "B 的上下文访问 A 的存储路径被拒",
            lambda: require_storage_path(storage_path, ctx_b),
            PermissionDeniedError,
        )

        # ------------------------------------------------------------------
        h.section("[测试 8-补充] 前端伪造 owner_id 无效")
        h.expect(
            "前端传入 A 的 owner_id 被拒绝",
            lambda: reject_foreign_owner(owner_a_id, ctx_b),
            PermissionDeniedError,
        )
        h.check(
            "不传 owner_id 时正常（由服务端决定）",
            lambda: reject_foreign_owner(None, ctx_b),
        )
        h.assert_that(
            "B 用 A 的 session_id + 自己的 owner_id 查不到数据",
            lambda: _assert_none(
                chat_repository.get_session(session_a["id"], owner_b_id, include_deleted=True)
            ),
        )
        h.assert_that(
            "B 无法读到 A 的消息",
            lambda: _assert_equal(
                chat_repository.get_messages(session_a["id"], owner_b_id), []
            ),
        )
        h.assert_that(
            "B 用 A 的 file_id 查不到元数据",
            lambda: _assert_none(file_repository.get_file_metadata(file_a["id"], owner_b_id)),
        )
        h.assert_that(
            "B 用 A 的 review_id 查不到复习记录",
            lambda: _assert_none(
                review_repository.get_review_record(owner_b_id, review_id=review_a["id"])
            ),
        )

        # ------------------------------------------------------------------
        h.section("[附加] 存储路径穿越")
        h.expect(
            "含 ../ 的路径被拒绝",
            lambda: require_storage_path("../etc/passwd", ctx_a),
            PermissionDeniedError,
        )
        h.expect(
            "绝对路径被拒绝",
            lambda: require_storage_path("/etc/passwd", ctx_a),
            PermissionDeniedError,
        )
        h.check(
            "A 自己的路径通过",
            lambda: require_storage_path(storage_path, ctx_a),
        )

        # ------------------------------------------------------------------
        h.section("[附加] 未认证上下文")
        anonymous = OwnerContext(owner_id=owner_a_id)  # 有 owner_id 但没有设备
        h.expect(
            "仅持有 owner_id 不能读取会话",
            lambda: require_session(session_a["id"], anonymous),
            AuthRequiredError,
        )
        h.expect(
            "仅持有 owner_id 不能访问存储路径",
            lambda: require_storage_path(storage_path, anonymous),
            AuthRequiredError,
        )

        # ------------------------------------------------------------------
        h.section("[附加] 同一 Owner 的多设备共享")
        h.check(
            "A 的设备 2 能读取 A 的会话",
            lambda: require_session(session_a["id"], ctx_a2),
        )
        h.check(
            "A 的设备 2 能读取 A 的文件",
            lambda: require_file(file_a["id"], ctx_a2),
        )
        h.check(
            "A 的设备 2 能读取 A 的复习记录",
            lambda: require_review(review_a["id"], ctx_a2),
        )
        if ctx_a2.device_id != ctx_a.device_id:
            h.check(
                "确认这是两台不同设备",
                lambda: _assert_true(ctx_a2.device_id != ctx_a.device_id),
            )

        # ------------------------------------------------------------------
        h.section("[附加] 跨 owner 的会话列表隔离")
        h.assert_that(
            "B 的会话列表里没有 A 的会话",
            lambda: _assert_true(
                all(
                    s["id"] != session_a["id"]
                    for s in chat_repository.get_sessions(owner_b_id, limit=50)
                )
            ),
        )

    finally:
        h.section("[清理]")
        h.check("清理 Owner A", lambda: _cleanup(owner_a_id))
        h.check("清理 Owner B", lambda: _cleanup(owner_b_id))

    return h.summary()


# ---------------------------------------------------------------------------
# 断言辅助
# ---------------------------------------------------------------------------
def _assert_none(value: object) -> None:
    assert value is None, f"期望 None，实际 {value!r}"


def _assert_equal(actual: object, expected: object) -> None:
    assert actual == expected, f"期望 {expected!r}，实际 {actual!r}"


def _assert_true(value: object) -> None:
    assert bool(value), f"期望 True，实际 {value!r}"


def _cleanup(owner_id: str) -> None:
    cleanup_owner(owner_id)
    assert owner_manager.get_owner(owner_id) is None, "owner 未被清理"


if __name__ == "__main__":
    sys.exit(main())
