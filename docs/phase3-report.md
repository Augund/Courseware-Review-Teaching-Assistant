# 阶段交接报告 · Phase 3（扫码绑定设备）

- 阶段：第三阶段 —— 二维码扫码绑定新设备
- 状态：**代码完成，离线测试全部通过；真实 DB 验收阻塞在「未执行 0005 迁移」**
- 数据库迁移：**新增 `database/migrations/0005_device_qr_binding.sql`，尚未执行**
- 已完成日期：2026-12-14

> 按你的指示，本阶段**只编写迁移文件，没有在 Supabase 上执行任何 SQL**。
> 因此真实数据库验收（`tests/test_qr_binding.py`）尚未运行。
> 实测确认当前库中 `device_bind_tickets` 不存在（PGRST205）。

---

## 1. 流程设计

电脑（已认证设备）与手机（未绑定）是两个独立的 Streamlit 会话，
**所有共享状态都在 Supabase 的 `device_bind_tickets` 表里**，两端各自轮询：

```
电脑                                手机
1. request_ticket() → 二维码/链接
                                    2. 扫码 → inspect_ticket()（只读展示）
                                    3. submit_request() → pending→requested
                                       手机同时拿到 claim_secret（只在会话里）
4. 轮询 status()：看到申请卡片
5. approve() → requested→approved
                                    6. 轮询 request_status()：看到 approved
                                    7. claim() → 新建独立 Device → consumed
8. 轮询 status() → consumed（绑定成功）
```

轮询用 `st.fragment(run_every=2)`（Streamlit 1.68 支持；旧版本自动退化为按钮刷新）。

---

## 2. 修改与新增的文件

| 文件 | 类型 | 说明 |
|---|---|---|
| `database/migrations/0005_device_qr_binding.sql` | **新增** | `device_bind_tickets` 表；`claim_device_bind_ticket()` 原子领取函数；RLS + 仅授权 `service_role` |
| `database/device_binding_repository.py` | **新增** | 票据 CRUD 与状态机；所有状态迁移都是**带前置状态的条件更新**；识别“迁移未执行” |
| `services/device_binding_service.py` | **新增** | 发起/查看/申请/批准/拒绝/取消/领取/过期；URL 构造；可达性判断；时间格式化 |
| `services/qr_service.py` | **新增** | 服务端生成二维码 PNG；未安装 `qrcode` 时**降级为文本链接** |
| `ui/device_qr_binding.py` | **新增** | 手机端扫码绑定页（确认 → 等待批准 → 自动领取并进聊天页） |
| `ui/device_management.py` | 修改 | 新增「📱 扫码绑定新设备」：二维码、剩余时间、申请卡片、批准/拒绝/取消、成功提示 |
| `ui/device_binding.py` | 修改 | 入口拦截 `?bind_ticket=`，优先渲染扫码页；完成后清除 URL 参数 |
| `auth/tokens.py` | 修改 | 新增 `bt_` 票据与 `bc_` claim secret 的生成与格式校验 |
| `auth/device_auth.py` | 修改 | `revoke_device` / `unbind_current_device` 时**作废该设备发起的未完成票据** |
| `config/settings.py` | 修改 | 新增 `APP_BASE_URL`、`BIND_TICKET_TTL_SECONDS`（300）、`BIND_TICKET_ACTIVE_LIMIT`（3） |
| `.streamlit/secrets.toml.example` | 修改 | 新增第五阶段配置说明 |
| `requirements.txt` | 修改 | 新增 `qrcode[pil]`（可选依赖，缺失自动降级） |
| `README.md` | 修改 | 扫码绑定步骤、安全说明、迁移 0005、排错、测试命令 |
| `tests/test_qr_token_offline.py` | **新增** | 离线纯逻辑测试（39 项） |
| `tests/test_qr_binding.py` | **新增** | 真实 Supabase 验收（迁移未执行时退出码 2） |
| `docs/phase3-report.md` | **新增** | 本报告 |

**未修改**：`agents/`、`flows/`、`tasks/`、`models/`、已有的 `schema.sql`/`0002`/`0003`/`0004`、
`services/review_service.py`、`services/file_service.py`、Owner Key 机制。

---

## 3. SQL Migration：`0005_device_qr_binding.sql`

### 3.1 新增表 `device_bind_tickets`

| 列 | 说明 |
|---|---|
| `id` | 主键 |
| `owner_id` | 归属 Owner（→ `owners`） |
| `initiator_device_id` | 发起绑定的电脑设备（→ `devices`，设备删除时级联） |
| `ticket_hash` | 票据 sha256（唯一） |
| `claim_hash` | 手机 claim secret 的 sha256 |
| `state` | `pending / requested / approved / consumed / cancelled / expired` |
| `requested_device_name` / `requested_user_agent` | 手机申请时上报 |
| `requested_at / approved_at / created_at / expires_at / closed_at` | 时间线 |
| `result_device_id` | 最终签发的新设备（→ `devices`） |

### 3.2 新增函数

`claim_device_bind_ticket(ticket_hash, claim_hash, device_token_hash)`

在**同一事务**里：`SELECT ... FOR UPDATE` 锁票 → 校验 `state='approved'`、未过期、
claim 匹配 → 条件更新为 `consumed` → 插入新 `devices` 行。返回空结果表示失败。
因此**一张票最多产出 1 台设备**，重复调用不会多签。

### 3.3 执行方式

Supabase Dashboard → SQL Editor → 粘贴整段 → Run（幂等）。

---

## 4. 安全对照表

| 要求 | 实现 |
|---|---|
| 二维码不含永久 Owner Key | 链接只有 `?bind_ticket=bt_...`，测试断言无 `ok_` |
| 二维码不含已签发 Device Token | 测试断言无 `dt_`，也不含 `owner_id` |
| 票据短期有效 | 默认 300 秒，可配 60–1800 |
| 票据只能使用一次 | 状态机 + `consumed` 后 `inspect/claim` 全部失败 |
| 同一二维码不能绑定多台设备 | `claim_device_bind_ticket()` 行锁 + 条件更新 |
| 服务端验证 | 所有校验在 Service/Repository 层，前端只传票据字面量 |
| 不能只凭二维码无限加入 | **必须电脑端批准**；未批准 claim 必然失败 |
| 截图 / 转发风险 | 一次性 + 短 TTL + 电脑显式批准 + claim secret 绑定申请会话 |
| 新设备独立 Token | `claim` 里新生成 `dt_`，与电脑 Token 无关联（有测试） |
| 可撤销 | 复用现有撤销机制；撤销后立即失效（有测试） |
| 失败/取消/超时使凭证失效 | 三种终态都会让后续 `inspect/submit/claim` 失败 |

其他：

- 手机页只显示 `Owner xxxxxxxx…` 与发起设备名，**不返回** owner_id 全值、哈希或 Key。
- 票据与 claim 在数据库里**只存 sha256**。
- 绑定成功后清除地址栏的 `bind_ticket` 参数，避免落入历史记录/Referer。
- 绑定页与设备管理页的操作全部基于 `OwnerContext`，跨 Owner 操作抛 `PermissionDeniedError`。

---

## 5. 真实结果

### 5.1 离线测试（已运行）

```
python -m tests.test_qr_token_offline
结果：39/39 通过，0 失败
```

覆盖：票据/claim 格式与熵、链接不含敏感数据、localhost 不可达判断、
参数解析容错、剩余时间与 mm:ss、二维码降级。

### 5.2 真实数据库验收（**未运行**）

```
python -m tests.test_qr_binding
[缺少数据库迁移] device_bind_tickets 不可用（PGRST205）
请到 Supabase → SQL Editor 执行：database/migrations/0005_device_qr_binding.sql
退出码：2
```

### 5.3 回归测试（真实运行）

| 命令 | 结果 |
|---|---|
| `test_device_binding` | 34/34 通过 |
| `test_device_revocation` | 33/33 通过（撤销时作废票据的新逻辑未影响原行为） |
| `test_data_isolation` | 30/30 通过 |
| `test_owner` | 16/17，1 跳过 |
| `test_app_smoke` | 7/7 通过 |
| `test_storage_quota_unit` | 53/53 通过 |
| `test_exam_snapshot` | 93/93 通过 |

---

## 6. 尚未解决的问题

1. **真实 DB 验收未执行**：需要先执行 `0005_device_qr_binding.sql`，
   然后运行 `python -m tests.test_qr_binding`。
2. **`qrcode` 未能在当前本机安装**：沙箱禁止 pip 写外部临时目录（`Permission denied`）。
   代码已做降级（页面直接显示可复制链接），**功能不受影响**；
   在 Streamlit Cloud 上 `requirements.txt` 会正常安装，届时自动出图。
   本地如需出图：在普通终端执行 `pip install "qrcode[pil]"`。
3. **`APP_BASE_URL` 未配置**：当前为相对路径，页面会提示“手机打不开”。
   部署到 Cloud 后设为正式域名即可；本地手机测试填局域网 IP。
4. **轮询依赖 `st.fragment(run_every=...)`**：Streamlit < 1.37 时无自动刷新，
   用户需要手动刷新页面（功能仍完整，只是不够顺滑）。
5. 未做端到端浏览器自动化（双设备真实扫码），本阶段以服务层测试 + 单页渲染验证。

---

## 7. 验收命令（待你执行）

```sql
-- Supabase → SQL Editor，整段执行
-- 内容见 database/migrations/0005_device_qr_binding.sql
```

```bash
python -m tests.test_qr_binding        # 期望 0 失败（退出码 0）
python -m tests.test_qr_token_offline  # 39/39
```
