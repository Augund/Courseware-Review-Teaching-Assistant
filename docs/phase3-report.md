# 阶段交接报告 · Phase 3（扫码绑定设备）

- 阶段：第三阶段 —— 二维码扫码绑定新设备
- 状态：**已完成并通过真实数据库验收（71/71）**
- 数据库迁移：`database/migrations/0005_device_qr_binding.sql` —— **已由用户执行**
- 已完成日期：2026-12-14

---

## 0. 验收补充记录（2026-12-14）

### 0.1 应用地址改为自动推断（不再要求 `APP_BASE_URL`）

用户反馈：未配置 `APP_BASE_URL` 时，页面报「当前地址手机打不开」且无法生成二维码。

原因：旧实现只读 `APP_BASE_URL`，从未使用 `st.context.url`（浏览器地址栏里的地址）。

修复（改 `services/device_binding_service.py`、`services/qr_service.py`、`ui/device_management.py`）：

新增 `resolve_base_url()`，优先级：

1. 调用方显式传入（测试）
2. Secrets 的 `APP_BASE_URL`（保留为**可选**覆盖项）
3. `st.context.url` —— Cloud 自动得到正式域名，局域网自动得到电脑 IP
4. 若第 3 步是 `localhost` / `127.0.0.1`，自动替换为服务器探测到的局域网 IP（`detect_lan_ip()`）

验证结果（模拟浏览器地址）：

| 浏览器地址 | 自动解析结果 | 来源 |
|---|---|---|
| `https://my-app.streamlit.app/` | `https://my-app.streamlit.app` | `detected` |
| `http://192.168.1.5:8501/` | `http://192.168.1.5:8501` | `detected` |
| `http://localhost:8501/` | `http://10.72.115.171:8501` | `detected-lan` |
| 拿不到地址 | 相对路径 + 明确提示 | `none` |

`TicketHandle` 新增 `url_source` 字段，电脑端按来源给出对应提示。
离线测试从 39 项增加到 **56 项**（新增地址推断/回退/斜杠处理用例）。

### 0.2 真实 DB 验收发现并修复一个缺陷

首次运行 `tests.test_qr_binding`：**69/71**，失败 2 项：

```
- 过期票据无法申请: 预期 BindingError，但正常返回
- 过期后状态被推进为 expired: 期望 'expired'，实际 'requested'
```

**根因（产品缺陷，非测试问题）**：`submit_request()` 只依赖数据库的条件更新
`WHERE state='pending'`，而该条件**不检查 `expires_at`**，导致已过期的票据
仍能被手机提交申请。`inspect_ticket()` 与 RPC 的 claim 都有过期校验，唯独这里漏了。

**修复**：`submit_request()` 在状态迁移前先读出票据，校验
「存在 → `state == pending` → 未过期」，过期时顺手 `expire_stale()` 落库，
再抛 `BindingError("二维码已过期，请在电脑上重新生成。")`。

**修复后**：

```
python -m tests.test_qr_binding
结果：71/71 通过，0 失败
```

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
结果：56/56 通过，0 失败
```

覆盖：票据/claim 格式与熵、链接不含敏感数据、**应用地址自动推断（含 localhost→局域网 IP）**、
localhost 不可达判断、参数解析容错、剩余时间与 mm:ss、二维码降级。

### 5.2 真实数据库验收（已通过）

```
python -m tests.test_qr_binding
结果：71/71 通过，0 失败
```

覆盖：票据哈希存储、链接不含 Owner Key/Device Token、
未批准不能领取、错误 claim 被拒、批准后领取独立 Token、
同票不可重复绑定、撤销生效、撤销作废票据、过期/取消/拒绝均不可用、
跨 Owner 拒绝、刷新不误绑。

### 5.3 回归测试（真实运行）

| 命令 | 结果 |
|---|---|
| `test_qr_token_offline` | 56/56 通过 |
| `test_device_binding` | 34/34 通过 |
| `test_device_revocation` | 33/33 通过 |
| `test_data_isolation` | 30/30 通过 |
| `test_app_smoke` | 7/7 通过 |
| `test_storage_quota` | 51/51 通过 |
| `test_exam_snapshot` | 93/93 通过 |
| `test_review_flow` | 46/46 通过 |
| `test_flow_recovery` | 33/33 通过 |
| `test_ui_services` | 52/52 通过 |

---

## 6. 尚未解决的问题

1. **`qrcode` 未能在当前本机安装**：沙箱禁止 pip 写外部临时目录（`Permission denied`）。
   代码已做降级（页面直接显示可复制链接），**功能不受影响**；
   在 Streamlit Cloud 上 `requirements.txt` 会正常安装，届时自动出图。
   本地如需出图：在普通终端执行 `pip install "qrcode[pil]"`。
2. **轮询依赖 `st.fragment(run_every=...)`**：Streamlit < 1.37 时无自动刷新，
   用户需要手动刷新页面（功能仍完整，只是不够顺滑）。
3. **双设备真实扫码未做浏览器端到端自动化**，本轮以服务层测试 + 渲染验证覆盖。
4. **`test_database` 的既有失败**（`update_session 重复实参`）仍未修，与本次无关。

---

## 7. 验收命令（已全部通过）

```bash
python -m tests.test_qr_binding        # 71/71 通过（真实 DB）
python -m tests.test_qr_token_offline  # 56/56 通过（离线）
```
