"""第四阶段 · 存储配额纯逻辑测试（离线，不碰 Supabase）。

运行：python -m tests.test_storage_quota_unit

覆盖（全部使用假存储/假 repository，零网络）：
  * 容量判定边界：等于剩余可用 / 多 1 字节 / 单文件 50 MB 上限；
  * 大小格式化；
  * 上传顺序（预留 → 上传 → 元数据 → 提交）与各类失败补偿；
  * 删除时 Storage 失败必须保留元数据；
  * 递归统计（多目录、单目录 > 100 条分页）；
  * 用量缓存 TTL 与主动失效。
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from auth.models import OwnerContext  # noqa: E402
from services import file_service, storage_quota_service  # noqa: E402
from services.storage_quota_service import (  # noqa: E402
    Usage,
    evaluate,
    format_bytes,
)
from storage.file_storage import (  # noqa: E402
    LIST_PAGE_SIZE,
    FileStorage,
    StorageError,
    StorageQuotaExceededError,
    UsageCache,
)
from tests.harness import Harness  # noqa: E402

MB = 1024 * 1024
GB = 1024 * MB
CTX = OwnerContext(owner_id="unit-owner", device_id="unit-device", device_name="unit")
SESSION_ID = "11111111-2222-3333-4444-555555555555"


# ---------------------------------------------------------------------------
# 假对象
# ---------------------------------------------------------------------------
class FakeBucket:
    """模拟 storage3 的 bucket：list 只返回一层 + 分页；info 返回 size。"""

    def __init__(self, tree: dict[str, list[dict[str, Any]]] | None = None) -> None:
        # 目录 -> 条目列表
        self.entries: dict[str, list[dict[str, Any]]] = tree or {}
        self.objects: dict[str, int] = {}

    def list(self, path: str | None = None, options: dict[str, Any] | None = None):
        options = options or {}
        items = list(self.entries.get(path or "", []))
        offset = int(options.get("offset") or 0)
        limit = int(options.get("limit") or 100)
        return items[offset : offset + limit]

    def info(self, path: str):
        if path not in self.objects:
            raise _NotFound(f"Object not found: {path}")
        return {"name": path.rsplit("/", 1)[-1], "size": self.objects[path], "id": "x"}

    def upload(self, path, data, options=None):
        self.objects[path] = len(data)
        return {"path": path}

    def download(self, path):
        return b"content"

    def remove(self, paths):
        removed = []
        for path in paths:
            if self.objects.pop(path, None) is not None:
                removed.append(path)
        return [{"name": p.rsplit("/", 1)[-1]} for p in removed]


class _NotFound(Exception):
    statusCode = 404


def _with_quota_doubles(fn) -> Any:
    """在假 repository / 假 settings 下执行一段服务层逻辑。"""

    def wrapper():
        originals = (
            storage_quota_service._count_reserved_bytes,
            storage_quota_service.current_usage,
            storage_quota_service.reserve,
        )
        storage_quota_service.current_usage = lambda use_cache=True: Usage(
            total_bytes=GB, used_bytes=350 * MB
        )
        storage_quota_service._count_reserved_bytes = lambda: 0
        try:
            return fn()
        finally:
            (
                storage_quota_service._count_reserved_bytes,
                storage_quota_service.current_usage,
                storage_quota_service.reserve,
            ) = originals

    return wrapper


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
def main() -> int:
    h = Harness("第四阶段 · 存储配额纯逻辑")

    # ==================================================================
    h.section("[A1] 大小格式化")
    h.assert_that("0 → 0 B", lambda: _eq(format_bytes(0), "0 B"))
    h.assert_that("512 → 512 B", lambda: _eq(format_bytes(512), "512 B"))
    h.assert_that("1536 → 1.5 KB", lambda: _eq(format_bytes(1536), "1.5 KB"))
    h.assert_that("350MB", lambda: _eq(format_bytes(350 * MB), "350 MB"))
    h.assert_that("1024MB → 1 GB", lambda: _eq(format_bytes(GB), "1 GB"))
    h.assert_that("50MB", lambda: _eq(format_bytes(50 * MB), "50 MB"))
    h.assert_that("None → 0 B", lambda: _eq(format_bytes(None), "0 B"))
    h.assert_that("负数 → 0 B", lambda: _eq(format_bytes(-5), "0 B"))

    # ==================================================================
    h.section("[A2] 容量判定边界")
    usage = Usage(total_bytes=GB, used_bytes=350 * MB)
    h.assert_that(
        "剩余 674 MB 时传 10 MB 允许",
        lambda: _eq(evaluate(usage, 10 * MB, max_file_bytes=50 * MB).allowed, True),
    )
    h.assert_that(
        "剩余空间恰好等于文件大小 → 允许",
        lambda: _eq(
            evaluate(
                Usage(total_bytes=GB, used_bytes=GB - 10 * MB),
                10 * MB,
                max_file_bytes=50 * MB,
            ).allowed,
            True,
        ),
    )
    h.assert_that(
        "多 1 字节 → 拒绝",
        lambda: _eq(
            evaluate(
                Usage(total_bytes=GB, used_bytes=GB - 10 * MB),
                10 * MB + 1,
                max_file_bytes=50 * MB,
            ).allowed,
            False,
        ),
    )
    h.assert_that(
        "超过单文件 50 MB → 拒绝并提示",
        lambda: _in(
            "单个文件上限",
            evaluate(usage, 60 * MB, max_file_bytes=50 * MB).reason or "",
        ),
    )
    h.assert_that(
        "空文件 → 拒绝",
        lambda: _eq(evaluate(usage, 0, max_file_bytes=50 * MB).allowed, False),
    )
    h.assert_that(
        "空间不足提示包含“请先删除已有课件”",
        lambda: _in(
            "请先删除已有课件",
            evaluate(Usage(total_bytes=GB, used_bytes=GB), 1, max_file_bytes=50 * MB).reason or "",
        ),
    )
    h.assert_that(
        "有未落地预留时提示会被占用",
        lambda: _in(
            "正在被其它上传占用",
            evaluate(
                Usage(total_bytes=GB, used_bytes=GB - MB, reserved_bytes=MB),
                1,
                max_file_bytes=50 * MB,
            ).reason
            or "",
        ),
    )
    h.assert_that(
        "available = total - used - reserved",
        lambda: _eq(
            Usage(total_bytes=GB, used_bytes=100 * MB, reserved_bytes=50 * MB).available_bytes,
            GB - 150 * MB,
        ),
    )
    h.assert_that(
        "remaining 扣除前不为负",
        lambda: _eq(Usage(total_bytes=GB, used_bytes=GB + 1).remaining_bytes, 0),
    )

    # ==================================================================
    h.section("[A3] 递归统计（含分页）")
    many = [
        {"name": f"f{i:03d}.txt", "id": str(i), "metadata": {"size": 10}}
        for i in range(LIST_PAGE_SIZE + 23)  # 超过一页，验证分页
    ]
    tree = {
        "": [
            {"name": "owner-a", "id": None, "metadata": None},
            {"name": "owner-b", "id": None, "metadata": None},
        ],
        "owner-a": [
            {"name": "s1", "id": None, "metadata": None},
            {"name": "s2", "id": None, "metadata": None},
        ],
        "owner-a/s1": [{"name": "a.pdf", "id": "1", "metadata": {"size": 1000}}],
        "owner-a/s2": many,
        "owner-b": [{"name": "b.pdf", "id": "2", "metadata": {"size": 500}}],
    }
    fake = FakeBucket(tree)

    class _TestStorage(FileStorage):
        """绕过 __init__（不读 secrets），并把 _bucket 指向假对象。"""

        def __init__(self, bucket_proxy):  # noqa: D401 - 测试替身
            self.bucket = "study-materials"
            self.max_upload_bytes = 50 * MB
            self.allowed_extensions = {"pdf": "application/pdf"}
            self._fake_proxy = bucket_proxy

        @property
        def _bucket(self):
            return self._fake_proxy

    storage = _TestStorage(fake)

    objects = storage.list_objects_recursive()
    h.assert_that(
        "递归统计到全部对象（含跨页）",
        lambda: _eq(len(objects), 2 + LIST_PAGE_SIZE + 23),
    )
    h.assert_that(
        "总字节数正确",
        lambda: _eq(sum(o["size"] for o in objects), 1000 + 500 + (LIST_PAGE_SIZE + 23) * 10),
    )
    h.assert_that(
        "usage_recursive 汇总一致",
        lambda: _eq(
            storage.usage_recursive()["total_bytes"],
            1000 + 500 + (LIST_PAGE_SIZE + 23) * 10,
        ),
    )
    h.assert_that(
        "按 owner 前缀只统计自己的",
        lambda: _eq(storage.usage_recursive("owner-a")["object_count"], 1 + LIST_PAGE_SIZE + 23),
    )
    h.assert_that(
        "空前缀不报错",
        lambda: _eq(storage.usage_recursive("nobody")["total_bytes"], 0),
    )

    # ==================================================================
    h.section("[A4] 单对象大小与存在性")
    fake.objects["owner-a/s1/a.pdf"] = 1000
    h.assert_that("info 读到大小", lambda: _eq(storage.get_object_size("owner-a/s1/a.pdf"), 1000))
    h.assert_that(
        "不存在的对象返回 None",
        lambda: _eq(storage.get_object_size("owner-a/s1/missing.pdf"), None),
    )

    # ==================================================================
    h.section("[A5] 用量缓存")
    cache = UsageCache(ttl_seconds=60)
    cache.set("k", {"total_bytes": 1})
    h.assert_that("命中", lambda: _eq(cache.get("k"), {"total_bytes": 1}))
    cache.invalidate("k")
    h.assert_that("手动失效", lambda: _eq(cache.get("k"), None))
    cache.set("k", 2)
    cache.invalidate()
    h.assert_that("全部失效", lambda: _eq(cache.get("k"), None))
    h.assert_that(
        "TTL=0 不缓存",
        lambda: _eq((lambda c: (c.set("x", 1), c.get("x"))[1])(UsageCache(ttl_seconds=0)), None),
    )

    # ==================================================================
    h.section("[A6] 上传流程与失败补偿")
    _test_upload_flow(h)

    # ==================================================================
    h.section("[A7] 删除保护")
    _test_delete_flow(h)

    # ==================================================================
    h.section("[A8] 迁移缺失识别与降级")
    _test_missing_schema(h)

    return h.summary()


# ---------------------------------------------------------------------------
# 0004 未执行时的行为
# ---------------------------------------------------------------------------
def _test_missing_schema(h: Harness) -> None:
    from database import storage_repository
    from database.supabase_client import RepositoryError
    from services.storage_quota_service import QuotaDecision

    h.assert_that(
        "PGRST205（表不存在）被识别为迁移缺失",
        lambda: _eq(
            storage_repository.is_missing_quota_schema(
                _pgrst_error(
                    "PGRST205",
                    "Could not find the table 'public.storage_reservations' in the schema cache",
                )
            ),
            True,
        ),
    )
    h.assert_that(
        "PGRST202（函数不存在）被识别为迁移缺失",
        lambda: _eq(
            storage_repository.is_missing_quota_schema(
                _pgrst_error("PGRST202", "Could not find the function public.reserve_storage_slot")
            ),
            True,
        ),
    )
    h.assert_that(
        "普通网络错误不会被误判",
        lambda: _eq(storage_repository.is_missing_quota_schema(RuntimeError("connection reset")), False),
    )

    # check_upload 在统计失败时给出明确原因而不是崩溃
    original = storage_quota_service.current_usage

    def boom(use_cache: bool = True):
        raise RepositoryError("统计桶 study-materials 的用量 失败：函数不存在")

    storage_quota_service.current_usage = boom
    try:
        decision = storage_quota_service.check_upload(1024)
        h.assert_that("统计失败时 check_upload 不抛异常", lambda: _eq(decision.allowed, False))
        h.assert_that(
            "提示中包含“无法读取存储空间”",
            lambda: _in("无法读取存储空间", decision.reason or ""),
        )
    finally:
        storage_quota_service.current_usage = original


class _PGRSTError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{{'code': '{code}', 'message': '{message}'}}")
        self.code = code
        self.message = message


def _pgrst_error(code: str, message: str) -> Exception:
    return _PGRSTError(code, message)


# ---------------------------------------------------------------------------
# 上传流程（假 Storage + 假 repository）
# ---------------------------------------------------------------------------
class _FakeRepo:
    """记录调用顺序的假 file_repository。"""

    def __init__(self, *, fail_create: bool = False) -> None:
        self.fail_create = fail_create
        self.created: list[dict[str, Any]] = []

    def create_file_record(self, owner_id, filename, storage_path, file_type, size, session_id=None):
        if self.fail_create:
            raise RuntimeError("模拟写库失败")
        row = {
            "id": "file-1",
            "owner_id": owner_id,
            "original_filename": filename,
            "storage_path": storage_path,
            "file_type": file_type,
            "file_size": size,
            "session_id": session_id,
        }
        self.created.append(row)
        return row

    def save_extracted_text(self, owner_id, file_id, text):
        return {"id": file_id, "extracted_text": text}


class _FakeStorage:
    def __init__(self, *, fail_upload: bool = False) -> None:
        self.fail_upload = fail_upload
        self.uploaded: list[str] = []
        self.deleted: list[str] = []
        self.objects: dict[str, int] = {}

    # FileStorage 接口的最小实现
    def validate_file(self, filename, data):
        if len(data) > 50 * MB:
            raise ValueError("文件过大")
        return {
            "original_filename": filename,
            "file_type": "md",
            "file_size": len(data),
            "content_type": "text/markdown",
        }

    def build_storage_path(self, owner_id, session_id, filename):
        return f"{owner_id}/{session_id}/{filename}"

    def ensure_unique_path(self, path):
        return path

    def upload_to_path(self, path, data, *, content_type=None, overwrite=False):
        if self.fail_upload:
            raise StorageError("模拟上传失败")
        self.objects[path] = len(data)
        self.uploaded.append(path)
        return path

    def delete_file(self, path):
        self.deleted.append(path)
        return self.objects.pop(path, None) is not None

    def file_exists(self, path):
        return path in self.objects


def _test_upload_flow(h: Harness) -> None:
    import services.file_service as svc

    data = b"# hello" * 100

    # --- 成功路径 -----------------------------------------------------
    calls: list[str] = []
    storage = _FakeStorage()
    repo = _FakeRepo()
    reservation = storage_quota_service.Reservation(
        reservation_id="11111111-1111-1111-1111-111111111111",
        storage_path="p",
        size_bytes=len(data),
        bucket="study-materials",
    )

    def fake_reserve(size, *, owner_id, storage_path):
        calls.append(f"reserve:{size}")
        return reservation

    def fake_commit(res, file_id=None):
        calls.append(f"commit:{file_id}")
        return True

    def fake_release(res):
        calls.append("release")
        return True

    originals = (
        svc.get_storage,
        svc.file_repository,
        svc.storage_quota_service.reserve,
        svc.storage_quota_service.commit,
        svc.storage_quota_service.release,
        svc.require_session,
    )
    svc.get_storage = lambda: storage
    svc.file_repository = repo
    svc.storage_quota_service.reserve = fake_reserve
    svc.storage_quota_service.commit = fake_commit
    svc.storage_quota_service.release = fake_release
    svc.require_session = lambda session_id, ctx: {"id": session_id}
    try:
        record = svc.upload_courseware(CTX, SESSION_ID, "a.md", data, extract=False)
        h.assert_that("上传成功返回元数据", lambda: _eq(record["id"], "file-1"))
        h.assert_that(
            "顺序：先预留 → 后上传 → 再提交",
            lambda: _eq(calls, [f"reserve:{len(data)}", "commit:file-1"]),
        )
        h.assert_that("对象确实写入", lambda: _eq(len(storage.uploaded), 1))
        h.assert_that("元数据记录了同一路径", lambda: _eq(repo.created[0]["storage_path"], storage.uploaded[0]))

        # --- 容量不足：不预留成功即拒绝，不碰 Storage -------------------
        calls.clear()
        storage = _FakeStorage()
        repo = _FakeRepo()
        svc.get_storage = lambda: storage
        svc.file_repository = repo
        svc.storage_quota_service.reserve = lambda *a, **k: None
        h.expect(
            "空间不足抛出 StorageQuotaExceededError",
            lambda: svc.upload_courseware(CTX, SESSION_ID, "a.md", data, extract=False),
            StorageQuotaExceededError,
        )
        h.assert_that("拒绝时没有上传对象", lambda: _eq(storage.uploaded, []))
        h.assert_that("拒绝时没有写元数据", lambda: _eq(repo.created, []))

        # --- 上传失败：释放预留 ----------------------------------------
        calls.clear()
        storage = _FakeStorage(fail_upload=True)
        repo = _FakeRepo()
        svc.get_storage = lambda: storage
        svc.file_repository = repo
        svc.storage_quota_service.reserve = fake_reserve
        h.expect(
            "上传失败抛 StorageError",
            lambda: svc.upload_courseware(CTX, SESSION_ID, "a.md", data, extract=False),
            StorageError,
        )
        h.assert_that("上传失败释放了预留", lambda: _in("release", calls))
        h.assert_that("上传失败没有写元数据", lambda: _eq(repo.created, []))

        # --- 写库失败：删除对象 + 释放预留 ------------------------------
        calls.clear()
        storage = _FakeStorage()
        repo = _FakeRepo(fail_create=True)
        svc.get_storage = lambda: storage
        svc.file_repository = repo
        h.expect(
            "写库失败抛出原异常",
            lambda: svc.upload_courseware(CTX, SESSION_ID, "a.md", data, extract=False),
            RuntimeError,
        )
        h.assert_that("写库失败删除了已上传对象", lambda: _eq(len(storage.deleted), 1))
        h.assert_that("写库失败后对象不存在", lambda: _eq(storage.objects, {}))
        h.assert_that("写库失败释放了预留", lambda: _in("release", calls))
        h.assert_that("没有残留元数据", lambda: _eq(repo.created, []))
    finally:
        (
            svc.get_storage,
            svc.file_repository,
            svc.storage_quota_service.reserve,
            svc.storage_quota_service.commit,
            svc.storage_quota_service.release,
            svc.require_session,
        ) = originals


# ---------------------------------------------------------------------------
# 删除流程
# ---------------------------------------------------------------------------
def _test_delete_flow(h: Harness) -> None:
    import services.file_service as svc

    class _MetaRepo:
        def __init__(self):
            self.deleted: list[str] = []

        def delete_file_metadata(self, owner_id, file_id):
            self.deleted.append(file_id)
            return True

    originals = (svc.get_storage, svc.file_repository, svc.require_file)
    try:
        row = {"id": "file-1", "storage_path": "owner/session/a.md", "original_filename": "a.md"}

        # 正常删除
        storage = _FakeStorage()
        storage.objects["owner/session/a.md"] = 10
        repo = _MetaRepo()
        svc.get_storage = lambda: storage
        svc.file_repository = repo
        svc.require_file = lambda file_id, ctx: row
        h.assert_that(
            "正常删除返回 True",
            lambda: _eq(svc.delete_courseware(CTX, "file-1"), True),
        )
        h.assert_that("对象被删除", lambda: _eq(storage.deleted, ["owner/session/a.md"]))
        h.assert_that("元数据被删除", lambda: _eq(repo.deleted, ["file-1"]))

        # Storage 删除失败（对象仍在）→ 必须保留元数据
        class _StubbornStorage(_FakeStorage):
            def delete_file(self, path):
                self.deleted.append(path)
                return False  # 假装没删掉

        storage = _StubbornStorage()
        storage.objects["owner/session/a.md"] = 10
        repo = _MetaRepo()
        svc.get_storage = lambda: storage
        svc.file_repository = repo
        h.expect(
            "Storage 删除失败抛 StorageError",
            lambda: svc.delete_courseware(CTX, "file-1"),
            StorageError,
        )
        h.assert_that("失败时元数据被保留", lambda: _eq(repo.deleted, []))
    finally:
        svc.get_storage, svc.file_repository, svc.require_file = originals


# ---------------------------------------------------------------------------
# 断言辅助
# ---------------------------------------------------------------------------
def _eq(actual, expected) -> None:
    assert actual == expected, f"期望 {expected!r}，实际 {actual!r}"


def _in(needle, haystack) -> None:
    assert needle in haystack, f"{needle!r} 不在 {haystack!r}"


if __name__ == "__main__":
    sys.exit(main())
