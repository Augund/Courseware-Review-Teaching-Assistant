"""第一阶段 · 数据库验收测试。

运行：
    python -m tests.test_database

覆盖：连接、会话增删改查、消息读写、JSONB 复习记录、Owner 隔离。
测试数据全部挂在随机 TEST_OWNER 下，结束时只清理自己的数据。
"""

from __future__ import annotations

import sys
import uuid
from pathlib import Path
from typing import Any, Callable

if __package__ in (None, ""):  # 允许 python tests/test_database.py
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from config.settings import ConfigurationError, get_settings  # noqa: E402
from database import chat_repository as chat  # noqa: E402
from database import owner_repository as owners  # noqa: E402
from database import review_repository as review  # noqa: E402
from database.supabase_client import (  # noqa: E402
    RepositoryError,
    ValidationError,
    get_supabase_client,
)

RESULTS: list[tuple[str, bool, str]] = []
TEST_OWNER = f"test-owner-{uuid.uuid4().hex[:12]}"
OTHER_OWNER = f"other-owner-{uuid.uuid4().hex[:12]}"


# ---------------------------------------------------------------------------
# 测试小工具
# ---------------------------------------------------------------------------
def ok(name: str) -> None:
    RESULTS.append((name, True, ""))
    print(f"  [PASS] {name}")


def fail(name: str, detail: str) -> None:
    RESULTS.append((name, False, detail))
    print(f"  [FAIL] {name}\n         {detail}")


def check(name: str, fn: Callable[[], Any]) -> Any:
    """执行一步，异常即失败并返回 None。"""
    try:
        value = fn()
    except Exception as exc:  # noqa: BLE001 - 测试里需要捕获一切
        fail(name, f"{type(exc).__name__}: {exc}")
        return None
    ok(name)
    return value


def expect_raises(name: str, fn: Callable[[], Any], exc_type: type[BaseException]) -> bool:
    """期望抛出指定异常。"""
    try:
        fn()
    except exc_type as exc:
        ok(f"{name}（抛出 {type(exc).__name__}）")
        return True
    except Exception as exc:  # noqa: BLE001
        fail(name, f"抛出了非预期异常 {type(exc).__name__}: {exc}")
        return False
    fail(name, "预期抛异常，但正常返回了")
    return False


def cleanup(owner_id: str) -> None:
    """只清理本次测试产生的数据，不触碰任何真实记录。"""
    client = get_supabase_client()
    # 顺序：叶子表 -> 主表
    for table in (
        "review_records",
        "chat_messages",
        "uploaded_files",
        "chat_sessions",
        "devices",
        "owners",
    ):
        try:
            client.table(table).delete().eq("owner_id", owner_id).execute()
        except Exception as exc:  # noqa: BLE001
            print(f"  [WARN] 清理 {table} 失败：{exc}")


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
def main() -> int:
    print("=" * 68)
    print("第一阶段 · 数据库验收测试")
    print(f"测试 Owner：{TEST_OWNER}")
    print("=" * 68)

    # --- 0. 配置与连接 ---------------------------------------------------
    print("\n[1/9] 配置与连接")
    settings = get_settings()
    try:
        settings.assert_ready()
        ok("配置完整（SUPABASE_URL / SUPABASE_KEY）")
    except ConfigurationError as exc:
        fail("配置完整", str(exc))
        return _summary()

    print(f"       url={settings.supabase_url}")
    print(f"       key_role={settings.key_role}")
    if not settings.is_server_key:
        print("  [WARN] 当前不是 service_role 密钥，写操作大概率会被 RLS 拒绝")

    client = check(
        "Supabase 连接成功",
        lambda: get_supabase_client().table("owners").select("id").limit(1).execute(),
    )
    if client is None:
        print("\n  连接失败，后续测试跳过。请先执行 database/schema.sql 并检查密钥。")
        return _summary()

    # --- 1. 准备 owner ---------------------------------------------------
    print("\n[2/9] Owner")
    owner_row = check("创建测试 owner", lambda: owners.ensure_owner(TEST_OWNER))
    if owner_row is None:
        return _summary()
    check("ensure_owner() 幂等（重复调用不报错）", lambda: _assert_duplicate_blocked(TEST_OWNER))

    # --- 2. 会话 ---------------------------------------------------------
    print("\n[3/9] 复习会话")
    session = check(
        "create_session()",
        lambda: chat.create_session(TEST_OWNER, title="[TEST] 阶段一验收会话"),
    )
    if session is None:
        cleanup(TEST_OWNER)
        return _summary()

    sessions = check("get_sessions() 能读到新会话", lambda: chat.get_sessions(TEST_OWNER))
    if sessions is not None:
        names = [s["id"] for s in sessions]
        if session["id"] in names:
            ok("新会话出现在列表中")
        else:
            fail("新会话出现在列表中", f"列表里没有 {session['id']}")

    updated = check(
        "update_session() 修改标题与阶段",
        lambda: chat.update_session(
            session["id"], TEST_OWNER, title="[TEST] 已更新标题", current_stage="outline"
        ),
    )
    if updated is not None:
        if updated["title"] == "[TEST] 已更新标题" and updated["current_stage"] == "outline":
            ok("更新结果正确")
        else:
            fail("更新结果正确", f"实际：{updated}")

    get_one = check(
        "get_session() 能按 id 读取", lambda: chat.get_session(session["id"], TEST_OWNER)
    )
    if get_one is None:
        fail("get_session() 返回非空", "返回 None")

    # --- 3. Owner 隔离 ---------------------------------------------------
    print("\n[4/9] Owner 隔离")
    other = check(
        "另一个 owner 读不到该会话",
        lambda: chat.get_session(session["id"], OTHER_OWNER),
    )
    if other is None:
        ok("隔离生效：他人 get_session() 返回 None")
    else:
        fail("隔离生效", f"竟然读到了别人的会话：{other.get('id')}")

    check(
        "另一个 owner 的会话列表为空",
        lambda: _assert_empty(chat.get_sessions(OTHER_OWNER)),
    )
    check(
        "update_session 禁止改 owner_id",
        lambda: _assert_validation(
            # 用 ** 展开，避免与位置参数 owner_id 冲突（否则先抛 TypeError）
            lambda: chat.update_session(session["id"], TEST_OWNER, **{"owner_id": "hacked"})
        ),
    )

    # --- 4. 消息 ---------------------------------------------------------
    print("\n[5/9] 聊天消息")
    msg1 = check(
        "save_message() 保存 user 消息",
        lambda: chat.save_message(TEST_OWNER, session["id"], "user", "第一章讲了什么？"),
    )
    msg2 = check(
        "save_message() 保存 assistant 消息",
        lambda: chat.save_message(
            TEST_OWNER, session["id"], "assistant", "第一章讲了进程调度。", "text"
        ),
    )
    if msg1 and msg2:
        messages = check(
            "get_messages() 按时间正序返回",
            lambda: chat.get_messages(session["id"], TEST_OWNER),
        )
        if messages is not None:
            if len(messages) >= 2 and messages[0]["role"] == "user":
                ok(f"消息顺序正确（共 {len(messages)} 条）")
            else:
                fail("消息顺序正确", f"实际 roles={[m['role'] for m in messages]}")

    check(
        "非法 role 被拒绝",
        lambda: _assert_validation(
            lambda: chat.save_message(TEST_OWNER, session["id"], "hacker", "x")
        ),
    )
    check(
        "把消息写进他人会话被拒绝",
        lambda: _assert_not_found(
            lambda: chat.save_message(OTHER_OWNER, session["id"], "user", "越权")
        ),
    )

    # --- 5. JSONB 复习记录 ----------------------------------------------
    print("\n[6/9] JSONB 复习记录")
    outline = {
        "title": "操作系统第一章",
        "knowledge_points": [
            {"name": "进程与线程", "importance": "high"},
            {"name": "调度算法", "importance": "medium"},
        ],
    }
    questions = [
        {"id": "q1", "type": "single", "stem": "哪个不是进程状态？", "options": ["就绪", "运行", "阻塞", "编译"]}
    ]
    answers = [{"id": "q1", "answer": "编译"}]
    rubrics = [{"id": "q1", "points": 10, "criteria": "选对得 10 分"}]
    user_answers = [{"id": "q1", "answer": "编译", "spent_seconds": 42}]
    grading = [{"id": "q1", "score": 10, "feedback": "正确"}]
    weak = ["调度算法"]

    record = check(
        "save_review_record() 写入 JSONB",
        lambda: review.save_review_record(
            TEST_OWNER,
            session["id"],
            course_outline=outline,
            exam_questions=questions,
            standard_answers=answers,
            grading_rubrics=rubrics,
            user_answers=user_answers,
            grading_results=grading,
            weak_knowledge_points=weak,
            total_score=88.5,
            status="graded",
        ),
    )
    if record is None:
        cleanup(TEST_OWNER)
        return _summary()

    fetched = check(
        "get_review_record() 读回记录",
        lambda: review.get_review_record(TEST_OWNER, review_id=record["id"]),
    )
    if fetched is not None:
        if fetched["course_outline"] == outline and fetched["weak_knowledge_points"] == weak:
            ok("JSONB 内容无损（嵌套结构一致）")
        else:
            fail("JSONB 内容无损", f"实际：{fetched.get('course_outline')}")
        if float(fetched["total_score"]) == 88.5:
            ok("total_score 精度正确（numeric(6,2)）")
        else:
            fail("total_score 精度正确", str(fetched["total_score"]))

    updated_rec = check(
        "update_review_record() 增量更新",
        lambda: review.update_review_record(
            TEST_OWNER, record["id"], total_score=91.0, status="completed"
        ),
    )
    if updated_rec is not None:
        if float(updated_rec["total_score"]) == 91.0 and updated_rec["status"] == "completed":
            ok("update 生效")
        else:
            fail("update 生效", str(updated_rec))

    check(
        "他人读不到该复习记录",
        lambda: _assert_none(
            review.get_review_record(OTHER_OWNER, review_id=record["id"])
        ),
    )

    # --- 6. 软删除 -------------------------------------------------------
    print("\n[7/9] 删除规则")
    deleted = check(
        "delete_session() 软删除",
        lambda: chat.delete_session(session["id"], TEST_OWNER),
    )
    if deleted:
        visible = check(
            "软删除后默认列表不再包含",
            lambda: chat.get_sessions(TEST_OWNER),
        )
        if visible is not None:
            if session["id"] not in [s["id"] for s in visible]:
                ok("soft delete 从默认列表隐藏")
            else:
                fail("soft delete 从默认列表隐藏", "仍然可见")
        check(
            "软删除后仍可显式读取",
            lambda: _assert_status(
                chat.get_session(session["id"], TEST_OWNER, include_deleted=True),
                "deleted",
            ),
        )

    # --- 7. 清理 ---------------------------------------------------------
    print("\n[8/9] 清理测试数据")
    check("删除本次测试 owner 的全部数据", lambda: _cleanup_and_verify(TEST_OWNER))
    check(
        "确认测试会话已消失",
        lambda: _assert_none(
            chat.get_session(session["id"], TEST_OWNER, include_deleted=True)
        ),
    )

    return _summary()


# ---------------------------------------------------------------------------
# 断言辅助
# ---------------------------------------------------------------------------
def _assert_duplicate_blocked(owner_id: str) -> None:
    owners.ensure_owner(owner_id)  # 第二次应命中已存在分支，不应报错


def _assert_empty(rows: list[dict[str, Any]]) -> None:
    assert rows == [], f"期望空列表，实际 {len(rows)} 条"


def _assert_none(value: Any) -> None:
    assert value is None, f"期望 None，实际 {value!r}"


def _assert_status(row: dict[str, Any] | None, expected: str) -> None:
    assert row is not None, "期望有记录，实际 None"
    assert row["status"] == expected, f"期望 status={expected}，实际 {row['status']}"


def _assert_validation(fn: Callable[[], Any]) -> None:
    try:
        fn()
    except ValidationError:
        return
    raise AssertionError("期望 ValidationError，但未抛出")


def _assert_not_found(fn: Callable[[], Any]) -> None:
    from database.supabase_client import NotFoundError

    try:
        fn()
    except NotFoundError:
        return
    raise AssertionError("期望 NotFoundError，但未抛出")


def _cleanup_and_verify(owner_id: str) -> None:
    cleanup(owner_id)
    row = owners.get_owner(owner_id)
    assert row is None, f"owner 未被清理：{row}"


# ---------------------------------------------------------------------------
# 汇总
# ---------------------------------------------------------------------------
def _summary() -> int:
    total = len(RESULTS)
    passed = sum(1 for _, ok_, _ in RESULTS if ok_)
    failed = total - passed

    print("\n" + "=" * 68)
    print(f"结果：{passed}/{total} 通过，{failed} 失败")
    if failed:
        print("\n失败项：")
        for name, ok_, detail in RESULTS:
            if not ok_:
                print(f"  - {name}: {detail}")
    print("=" * 68)
    return 0 if failed == 0 and total > 0 else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except RepositoryError as exc:
        print(f"\n[FATAL] 数据库访问失败：{exc}")
        sys.exit(2)
