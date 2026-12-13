# 阶段交接报告 · Phase 2（单 Bucket 项目总容量管理）

- 阶段：第二阶段 —— `study-materials` 单桶，1 GB 项目容量 / 50 MB 单文件
- 状态：**已完成并通过真实数据库验收（51/51）**
- 数据库迁移：`database/migrations/0004_storage_quota.sql` —— **已由用户执行**
- 已完成日期：2026-12-14

---

## 0. 验收结果修正记录（2026-12-14）

首次运行 `tests.test_storage_quota` 结果为 **47/48**，唯一失败项：

```
- 过期预留被回收后额度可用: 期望 True，实际 False
```

### 根因：测试用例自身的断言错误，不是产品缺陷

该用例把「项目总容量」设为 `已用 + 1 字节`，然后要求成功预留 `2 MB`。
这在数学上不可能满足，与过期回收无关。

逐步复现（真实数据库）：

```
usage: used_bytes = 742106
reserve expired        → 成功（status=reserved）
force expire           → 过期时间推到 2000-01-01
storage_reserved_total → 0      ← 过期预留确实已被回收
目标 total_bytes       → 742107（已用 + 1）
预留 2 MB @ total=742107 → None ← 物理上不可能，与回收无关
过期行 status          → released ← 回收逻辑正确执行
```

**结论：`reserve_storage_slot()` 的过期回收（`status='released'`）本身工作正常。**

### 修正内容（仅改测试，未改产品代码）

重写 `[10] 预留过期自动回收`，把预算设为「已用 + 1 MB」，并拆成 6 个互相独立的断言：

1. 过期前可以预留；
2. **预留有效期内**第二份 1 MB 申请被拒绝（证明额度真的被占用）；
3. 有效预留计入 `storage_reserved_total`（= 1 MB）；
4. 强制过期后 `storage_reserved_total` 归零；
5. 过期后同一额度可再次预留（原失败项）；
6. 过期记录状态变为 `released`（原来该断言允许 `released` 或 `reserved`，过宽，现收紧）。

### 修正后结果

```
python -m tests.test_storage_quota
结果：51/51 通过，0 失败
```

清理核查（测试结束后）：

```
bucket usage: {'object_count': 1, 'total_bytes': 742106}   ← 仍是原有课件
active reservations: 0
reservation rows: 0
uploaded_files: [('SWE202 Topic 06-3 Interaction Diagrams.pdf', 742106)]
owners: 1   reviews: 1
```

---

## 1. 设计要点（按已确认的两个选型）

| 决策 | 采用 |
|---|---|
| 元数据写入顺序 | **方案 B**：校验 → 预选路径 → 原子预留 → 上传对象 → 写 `uploaded_files` → 提交预留 |
| 已用空间口径 | **方案 A**：以 Storage 真实对象为准（`storage.objects`），不依赖本地记录 |

- 只有一个桶 `study-materials`（private，未迁移、未删除任何已有课件）。
- **不新增 `bucket_id`、不建多桶表、不做选桶逻辑**（旧 10 桶方案已作废）。
- 1 GB 是**应用级限制**，界面与 README 都明确标注，不冒充 Supabase 官方配额。

---

## 2. 修改与新增的文件

| 文件 | 类型 | 说明 |
|---|---|---|
| `database/migrations/0004_storage_quota.sql` | **新增** | `storage_reservations` 表；`storage_usage_total()` / `storage_usage_by_prefix()` / `storage_reserved_total()` / `reserve_storage_slot()` / `commit_storage_reservation()` / `release_storage_reservation()`；全部 `SECURITY DEFINER` + 只授权 `service_role` |
| `database/storage_repository.py` | **新增** | 唯一访问预留表与 RPC 的地方；识别“迁移未执行”并给出可操作错误 |
| `services/storage_quota_service.py` | **新增** | 容量判定（纯函数）、用量快照、预留/提交/释放、空间摘要、字节格式化 |
| `services/file_service.py` | 重写 | 预留式上传 + 三类失败补偿；删除改为“确认对象已删才删元数据”；新增 `count_courseware` / `download_courseware` / `storage_summary` / `check_upload_size` |
| `storage/file_storage.py` | 修改 | 新增 `upload_to_path()`、`ensure_unique_path()`、`get_object_size()`（`bucket.info`）、`list_objects_recursive()`（显式递归 + 分页）、`UsageCache`；`delete_file` 后自动失效缓存；错误文案不再硬编码桶名 |
| `config/settings.py` | 修改 | `DEFAULT_MAX_UPLOAD_MB` 25 → **50**；新增 `STORAGE_TOTAL_MB`（1024）、`STORAGE_RESERVATION_TTL_SECONDS`（900）、`STORAGE_USAGE_CACHE_SECONDS`（60） |
| `.streamlit/secrets.toml` | 修改 | `MAX_UPLOAD_MB = 50`，新增 `STORAGE_TOTAL_MB = 1024`（真实密钥未动） |
| `.streamlit/secrets.toml.example` | 修改 | 同步新配置项与说明 |
| `ui/sidebar.py` | 修改 | 新增「💾 存储空间」面板（总容量/已用/剩余/课件数/单文件上限/进度条）；课件条目增加删除按钮 + 二次确认 |
| `ui/chat.py` | 修改 | 上传区显示待上传文件大小与空间检查结果；上传前预检；空间不足时给出明确错误 |
| `README.md` | 修改 | 容量说明、0004 迁移步骤、自检 SQL、故障排查、安全与限制 |
| `tests/test_storage_quota_unit.py` | **新增** | 离线纯逻辑测试（53 项） |
| `tests/test_storage_quota.py` | **新增** | 真实 Supabase 验收（迁移未执行时明确跳过并退出码 2） |
| `docs/phase2-report.md` | **新增** | 本报告 |

**未修改**：`agents/`、`flows/`、`tasks/`、`models/`、`auth/`、`database/schema.sql`、`0002`、`0003`、`database/file_repository.py`（无需 `bucket_id`）、`services/review_service.py`（`attach_file()` 继续用 `storage_path`）。

---

## 3. SQL Migration：`0004_storage_quota.sql`

### 3.1 新增表

```sql
public.storage_reservations (
    id uuid pk,
    owner_id text → owners(owner_id) on delete cascade,
    storage_path text not null,
    file_size bigint check (> 0),
    status text check in ('reserved','committed','released'),
    file_id uuid → uploaded_files(id) on delete set null,
    created_at, expires_at, closed_at
)
```

只用于表示**“尚未落地的上传所占的字节数”**，不参与最终已用空间统计。

### 3.2 新增函数

| 函数 | 作用 | 权限 |
|---|---|---|
| `storage_usage_total(bucket)` | 全桶对象数 + 总字节 | 仅 service_role |
| `storage_usage_by_prefix(bucket, prefix)` | 按前缀统计（如某 Owner） | 仅 service_role |
| `storage_reserved_total()` | 全局有效预留字节数 | 仅 service_role |
| `reserve_storage_slot(...)` | 原子“检查 + 占用”，不足返回空 | 仅 service_role |
| `commit_storage_reservation(id, file_id)` | 标记已落地（幂等） | 仅 service_role |
| `release_storage_reservation(id)` | 归还额度（幂等） | 仅 service_role |

全部 `SECURITY DEFINER`，且 `revoke ... from public, anon, authenticated`。

### 3.3 执行方式

Supabase Dashboard → SQL Editor → 粘贴整段 → Run（幂等，可重复执行）。执行后自检见 README 第 5 节。

---

## 4. 真实结果

### 4.1 离线测试（已运行）

```
python -m tests.test_storage_quota_unit
结果：53/53 通过，0 失败
```

覆盖：格式化；`used+size == total` 允许 / `+1` 拒绝 / 单文件 50 MB 上限；递归统计（跨页 >100 条）；单对象大小；用量缓存 TTL 与失效；上传顺序与 3 类补偿；删除保护；迁移缺失识别与降级。

### 4.2 真实数据库验收（已通过）

```
python -m tests.test_storage_quota
结果：51/51 通过，0 失败
```

覆盖：统计一致性、20 MB 正常上传记账、51 MB 拒绝、剩余空间不足拒绝、恰好占满边界、
删除后空间下降、Storage 删除失败保留元数据、并发不超卖（10 个抢 3 份额度只成功 3 个）、
跨 Owner 隔离、预留过期回收。

### 4.3 回归测试（真实运行，迁移执行后）

| 命令 | 结果 |
|---|---|
| `test_storage_quota` | **51/51 通过** |
| `test_storage_quota_unit` | 53/53 通过 |
| `test_ui_services` | **52/52 通过**（迁移前为 48/49，已恢复并新增配额用例） |
| `test_storage` | 36/36 通过 |
| `test_exam_snapshot` | 93/93 通过 |
| `test_review_flow` | 46/46 通过 |
| `test_flow_recovery` | 33/33 通过 |
| `test_data_isolation` | 30/30 通过 |
| `test_device_binding` | 34/34 通过 |
| `test_device_revocation` | 33/33 通过 |
| `test_app_smoke` | 7/7 通过 |
| `test_database` | 32/33（既有失败，与本次改动无关） |

**已有数据完好性核查**：原 PDF 仍在（742,106 字节），`uploaded_files` 1 条、
`owners` 1 条、`review_records` 1 条，均未变动。

---

## 5. 如何统计 `study-materials` 的真实大小

1. **主路径（生产）**：`storage_usage_total('study-materials')`，SQL 在 `storage.objects`
   上直接求和（`metadata->>'size'`，缺失时退回 `contentLength`），一次查询完成。
2. **兜底（Python）**：`FileStorage.list_objects_recursive()` 显式递归 + 每层 100 条分页；
   实测与 SQL 结果一致（1 个对象 / 742,106 字节）。
3. **单对象**：`FileStorage.get_object_size(path)`（`bucket.info()` 的 `size` 字段），
   不存在返回 `None`。
4. **展示**：`storage_quota_service.storage_summary()`，已用/对象数带 60s 缓存，
   上传/删除/预留提交后主动失效。

---

## 6. 1 GB 与并发控制

- 判定：`used + reserved + size > total` → 拒绝（边界 `<=` 允许，有测试）。
- `reserve_storage_slot()` 在 `pg_advisory_xact_lock` 下完成
  「回收过期预留 → 读真实已用 → 累加未落地预留 → 判断 → 插入预留」，
  锁键为固定常量（全局 1 GB，必须跨 Owner 串行）。
- 预留 TTL 默认 900 秒，进程崩溃后由下一次预留自动回收。
- 失败补偿：上传失败 → 释放预留；写库失败 → 删对象 + 释放预留；两者都不留记录。
- 删除：先删对象并 `exists()` 复核，成功后才删元数据；失败则保留记录并报错。

---

## 7. 50 MB 单文件限制核查

| 位置 | 修改前 | 修改后 |
|---|---|---|
| 桶 `file_size_limit` | 52,428,800 | 不变 ✅ |
| `config.DEFAULT_MAX_UPLOAD_MB` | 25 | **50** ✅ |
| `secrets.toml` 的 `MAX_UPLOAD_MB` | 25 | **50** ✅ |
| `.streamlit/config.toml` `maxUploadSize` | 50 | 不变 ✅ |
| `file_repository.MAX_FILE_SIZE_BYTES` | 50 MB | 不变 ✅ |

---

## 8. 已验证：迁移缺失时的安全行为

未执行 0004 时，上传会在第一步就被拒绝：

```
QuotaSchemaMissingError: 预留存储容量 失败：reserve_storage_slot() 不存在。
请先在 Supabase SQL Editor 执行 database/migrations/0004_storage_quota.sql
```

不会出现“绕过容量检查直接写 Storage”的情况。侧边栏空间面板会显示
“⚠️ 存储空间统计不可用（请检查 0004 迁移是否已执行）”。

---

## 9. 尚未解决的问题

1. **浏览器端硬限制**：Streamlit `maxUploadSize = 50` 会先于服务端拦截超大文件，
   因此“上传 51 MB 被拒绝”的端到端路径在 Cloud 上由 Streamlit 拦截，
   服务端仍保留同样的校验（`tests/test_storage_quota.py` 在服务端直接验证）。
2. **`storage_reservations` 无自动清理任务**：过期记录保留为 `released` 状态用于排查，
   如需定期清理可另加 `pg_cron` 任务（不属本阶段）。
3. `test_database` 仍有一个**改动前就存在**的测试写法失败
   （`update_session 禁止改 owner_id`，Python 重复实参），未修。
4. 空间面板的 60 秒缓存意味着**其它设备**上传后，本机最多 60 秒后才刷新；
   本机自己上传/删除会立即失效缓存。

---

## 10. 验收命令（已全部通过）

```bash
python -m tests.test_storage_quota       # 51/51 通过
python -m tests.test_storage_quota_unit  # 53/53 通过
python -m tests.test_ui_services         # 52/52 通过
```
