"""第一阶段 · Storage 验收测试。

运行：
    python -m tests.test_storage

覆盖：文件类型/大小校验、5 种格式上传、下载、存在性、元数据、
     签名 URL、删除，以及 uploaded_files 元数据与 Storage 的一致性。
测试对象全部放在随机 TEST_OWNER 目录下，结束时精确删除。
"""

from __future__ import annotations

import sys
import uuid
from pathlib import Path
from typing import Any, Callable

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from config.settings import ConfigurationError, get_settings  # noqa: E402
from database import chat_repository as chat  # noqa: E402
from database import file_repository as files  # noqa: E402
from database import owner_repository as owners  # noqa: E402
from database.supabase_client import (  # noqa: E402
    NotFoundError,
    RepositoryError,
    ValidationError,
    get_supabase_client,
)
from storage.file_storage import FileStorage, get_storage  # noqa: E402

RESULTS: list[tuple[str, bool, str]] = []
TEST_OWNER = f"test-owner-{uuid.uuid4().hex[:12]}"

# 最小可用的假文件内容（只用于验证存储链路与魔数校验）
SAMPLES: dict[str, bytes] = {
    "pdf": b"%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\ntrailer<</Root 1 0 R>>\n%%EOF\n",
    "docx": b"PK\x03\x04\x14\x00\x00\x00fake-docx-payload",
    "pptx": b"PK\x03\x04\x14\x00\x00\x00fake-pptx-payload",
    "txt": "纯文本课件内容：第一章 操作系统概述".encode("utf-8"),
    "md": b"# Chapter 1\n\n- process\n- thread\n",
}
UPLOADED_PATHS: list[str] = []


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
    try:
        value = fn()
    except Exception as exc:  # noqa: BLE001
        fail(name, f"{type(exc).__name__}: {exc}")
        return None
    ok(name)
    return value


def expect_raises(name: str, fn: Callable[[], Any], exc_type: type[BaseException]) -> bool:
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


def cleanup_db(owner_id: str) -> None:
    client = get_supabase_client()
    for table in ("review_records", "chat_messages", "uploaded_files", "chat_sessions", "owners"):
        try:
            client.table(table).delete().eq("owner_id", owner_id).execute()
        except Exception as exc:  # noqa: BLE001
            print(f"  [WARN] 清理 {table} 失败：{exc}")


def cleanup_storage(storage: FileStorage) -> None:
    for path in list(UPLOADED_PATHS):
        try:
            storage.delete_file(path)
        except Exception as exc:  # noqa: BLE001
            print(f"  [WARN] 清理对象 {path} 失败：{exc}")


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
def main() -> int:
    print("=" * 68)
    print("第一阶段 · Storage 验收测试")
    print(f"测试 Owner：{TEST_OWNER}")
    print("=" * 68)

    # --- 0. 配置 ---------------------------------------------------------
    print("\n[1/9] 配置与客户端")
    settings = get_settings()
    try:
        settings.assert_ready()
        ok("配置完整")
    except ConfigurationError as exc:
        fail("配置完整", str(exc))
        return _summary()

    if not settings.is_server_key:
        print("  [WARN] 当前不是 service_role 密钥，上传大概率失败")

    try:
        storage = get_storage()
        ok(f"Storage 客户端就绪（bucket={storage.bucket}）")
    except Exception as exc:  # noqa: BLE001
        fail("Storage 客户端就绪", str(exc))
        return _summary()

    print(f"       桶大小上限：{storage.max_upload_bytes // (1024 * 1024)}MB")
    print(f"       允许类型：{sorted(storage.allowed_extensions)}")

    # --- 1. 准备 ---------------------------------------------------------
    print("\n[2/9] 准备测试 owner 与会话")
    if check("创建测试 owner", lambda: owners.ensure_owner(TEST_OWNER)) is None:
        return _summary()
    session = check(
        "创建测试会话",
        lambda: chat.create_session(TEST_OWNER, title="[TEST] Storage 验收会话"),
    )
    session_id = session["id"] if session else None

    # --- 2. 校验规则 -----------------------------------------------------
    print("\n[3/9] 文件校验（类型 / 大小 / 魔数）")
    tiny = FileStorage(max_upload_bytes=1024)
    expect_raises(
        "拒绝不支持的扩展名 .exe",
        lambda: tiny.validate_file("virus.exe", b"MZ\x90\x00"),
        ValidationError,
    )
    expect_raises(
        "拒绝超过大小上限的文件",
        lambda: tiny.validate_file("big.pdf", b"%PDF-1.4" + b"x" * 4096),
        ValidationError,
    )
    expect_raises(
        "拒绝伪造扩展名（.exe 改名 .pdf）",
        lambda: tiny.validate_file("fake.pdf", b"MZ\x90\x00not-a-pdf"),
        ValidationError,
    )
    expect_raises(
        "拒绝空文件",
        lambda: tiny.validate_file("empty.txt", b""),
        ValidationError,
    )
    check(
        "路径清洗：目录穿越被中和",
        lambda: _assert_safe_path(
            storage.build_storage_path(TEST_OWNER, session_id, "../../etc/passwd.pdf")
        ),
    )

    # --- 3. 五种格式上传 -------------------------------------------------
    print("\n[4/9] 上传（PDF / DOCX / PPTX / TXT / MD）")
    first_upload: dict[str, Any] | None = None
    for ext, payload in SAMPLES.items():
        upload = check(
            f"upload_file() .{ext}",
            lambda e=ext, p=payload: storage.upload_file(
                owner_id=TEST_OWNER,
                session_id=session_id,
                filename=f"sample.{e}",
                data=p,
            ),
        )
        if upload is None:
            continue
        UPLOADED_PATHS.append(upload["storage_path"])
        if ext == "pdf":
            first_upload = upload

    if first_upload is None:
        cleanup_db(TEST_OWNER)
        cleanup_storage(storage)
        return _summary()

    path = first_upload["storage_path"]
    if path.startswith(f"{TEST_OWNER}/{session_id}/"):
        ok(f"路径规范正确：{path}")
    else:
        fail("路径规范正确", f"实际 {path}")

    # --- 4. 存在性 / 元数据 / 下载 ---------------------------------------
    print("\n[5/9] 存在性、对象元数据、下载")
    check(
        "file_exists() 对已上传返回 True",
        lambda: _assert_true(storage.file_exists(path)),
    )
    check(
        "file_exists() 对不存在返回 False",
        lambda: _assert_false(storage.file_exists(f"{TEST_OWNER}/_unassigned/nope.pdf")),
    )

    obj_meta = check(
        "get_file_metadata() 返回对象信息",
        lambda: storage.get_file_metadata(path),
    )
    if obj_meta is not None:
        print(f"       对象元数据：{ {k: obj_meta.get(k) for k in ('name', 'id')} }")

    downloaded = check("download_file() 下载成功", lambda: storage.download_file(path))
    if downloaded is not None:
        if downloaded == SAMPLES["pdf"]:
            ok("下载内容与上传一致（字节级）")
        else:
            fail("下载内容与上传一致", f"长度 {len(downloaded)} vs {len(SAMPLES['pdf'])}")

    signed = check(
        "create_signed_url() 生成短期签名 URL",
        lambda: storage.create_signed_url(path, expires_in=60),
    )
    if signed:
        if signed.startswith("http") and "token=" in signed:
            ok("签名 URL 格式正确（私有桶访问方式）")
        else:
            fail("签名 URL 格式正确", signed[:80])

    # --- 5. 数据库元数据 -------------------------------------------------
    print("\n[6/9] 数据库元数据（uploaded_files）")
    record = check(
        "create_file_record() 写入元数据",
        lambda: files.create_file_record(
            TEST_OWNER,
            first_upload["original_filename"],
            first_upload["storage_path"],
            first_upload["file_type"],
            first_upload["file_size"],
            session_id=session_id,
        ),
    )
    if record is None:
        cleanup_storage(storage)
        cleanup_db(TEST_OWNER)
        return _summary()

    fetched = check(
        "get_file_metadata() 读回元数据",
        lambda: files.get_file_metadata(record["id"], TEST_OWNER),
    )
    if fetched is not None:
        if fetched["storage_path"] == path and fetched["file_size"] == len(SAMPLES["pdf"]):
            ok("元数据与 Storage 对象一致")
        else:
            fail("元数据与 Storage 对象一致", str(fetched))

    by_path = check(
        "get_file_by_storage_path() 反查成功",
        lambda: files.get_file_by_storage_path(path, TEST_OWNER),
    )
    if by_path is None:
        fail("get_file_by_storage_path() 返回非空", "返回 None")

    # --- 6. 元数据更新（解析文本） ---------------------------------------
    print("\n[7/9] 元数据更新")
    updated = check(
        "update_file_metadata() 写入 extracted_text",
        lambda: files.save_extracted_text(TEST_OWNER, record["id"], "第一章 操作系统概述……"),
    )
    if updated is not None:
        if updated.get("extracted_text", "").startswith("第一章"):
            ok("extracted_text 已更新")
        else:
            fail("extracted_text 已更新", str(updated.get("extracted_text")))

    check(
        "元数据更新失败会被拒绝（越权）",
        lambda: _assert_not_found(
            lambda: files.update_file_metadata(
                f"other-owner-{uuid.uuid4().hex[:8]}", record["id"], extracted_text="x"
            )
        ),
    )

    # --- 7. 删除 ---------------------------------------------------------
    print("\n[8/9] 删除（对象 + 元数据）")
    removed = check("delete_file() 删除对象", lambda: storage.delete_file(path))
    if removed:
        check(
            "删除后 file_exists() 为 False",
            lambda: _assert_false(storage.file_exists(path)),
        )
        if path in UPLOADED_PATHS:
            UPLOADED_PATHS.remove(path)

    check(
        "delete_file_metadata() 删除元数据",
        lambda: _assert_true(files.delete_file_metadata(TEST_OWNER, record["id"])),
    )
    check(
        "删除后元数据查不到",
        lambda: _assert_none(files.get_file_metadata(record["id"], TEST_OWNER)),
    )
    check(
        "重复删除对象是幂等的",
        lambda: _assert_false(storage.delete_file(path)),
    )

    # --- 8. 清理 ---------------------------------------------------------
    print("\n[9/9] 清理")
    check("清理剩余测试对象", lambda: _cleanup_storage_ok(storage))
    check("清理测试数据库记录", lambda: _cleanup_db_ok(TEST_OWNER))

    return _summary()


# ---------------------------------------------------------------------------
# 断言辅助
# ---------------------------------------------------------------------------
def _assert_true(value: Any) -> None:
    assert value is True, f"期望 True，实际 {value!r}"


def _assert_false(value: Any) -> None:
    assert value is False, f"期望 False，实际 {value!r}"


def _assert_none(value: Any) -> None:
    assert value is None, f"期望 None，实际 {value!r}"


def _assert_safe_path(value: str) -> None:
    assert value.startswith(TEST_OWNER + "/"), value
    assert "../" not in value, value
    assert value.endswith("passwd.pdf"), value


def _assert_not_found(fn: Callable[[], Any]) -> None:
    try:
        fn()
    except NotFoundError:
        return
    raise AssertionError("期望 NotFoundError，但未抛出")


def _cleanup_storage_ok(storage: FileStorage) -> None:
    """删除残留对象，并用「Storage 的真实状态」断言。

    之前的写法断言 `UPLOADED_PATHS == []`；但 cleanup_storage() 只删对象、
    不清列表，于是清理成功却误报「仍有残留」。
    """
    tracked = list(UPLOADED_PATHS)          # 先记下所有处理过的路径
    cleanup_storage(storage)
    UPLOADED_PATHS.clear()
    still_there = [p for p in tracked if storage.file_exists(p)]
    assert not still_there, f"Storage 中确实还有残留：{still_there}"


def _cleanup_db_ok(owner_id: str) -> None:
    cleanup_db(owner_id)
    assert owners.get_owner(owner_id) is None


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
        print(f"\n[FATAL] Storage/数据库访问失败：{exc}")
        sys.exit(2)
