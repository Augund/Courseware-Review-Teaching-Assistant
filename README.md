# 个人 AI 复习 Agent

一个部署在 **Streamlit Community Cloud** 上的个人复习助手：上传课件 → AI 整理大纲 → 自动出题 → 作答 → 批改给分 → 薄弱点与复习建议。所有数据存在 **Supabase**（PostgreSQL + 私有 Storage），手机和电脑访问同一个网址、同一个 Owner，共享聊天记录、课件与测验结果。

---

## 1. 能力概览

- **课件上传**：PDF / DOCX / PPTX / TXT / MD，存 Supabase 私有桶，不落 Streamlit 本地磁盘
- **项目容量管理**：单桶 `study-materials`，总容量 1 GB、单文件 50 MB；上传前检查、并发预留、删除即时回收，侧边栏显示已用 / 剩余
- **多设备统一身份**：Owner ID + Owner Key + 独立设备 Token（Cookie 持久化，可随时撤销）
- **扫码绑定新设备**：电脑生成一次性二维码，手机扫码提交申请，**电脑批准**后手机获得独立 Device Token
- **四个 CrewAI Agent**：Outline Teacher（大纲）、Examiner（出题）、Grading Teacher（批改）Course Tutor（答疑）
- **CrewAI Flow**：6 阶段状态机，状态落 Supabase，刷新/重启不丢进度
- **公开卷 / 内部卷分离**：标准答案与评分规则永不进入前端数据结构
- **百分制**：实际得分 / 原始总分 × 100，分数由代码重算，不采信模型
- **原题可回看**：试卷生成即落库为不可变快照；提交、批改、刷新、重开历史会话后都能看到原题干、选项、你的答案与每题得分
- **重练不覆盖**：重新出题/错题重练会**新建一条测验记录**，旧试卷与成绩保留，可在「测验记录」里回看
- **错题重练**：按薄弱知识点生成只含该知识点的子大纲再出题

---

## 2. 架构

```
Streamlit (app.py)
   │
   ├─ ui/           渲染层：聊天、答题、报告、侧边栏、设备管理、绑定页
   ├─ services/     业务层：流程编排、评分规则、建议、上传、答疑
   │     └── flows/  CrewAI Flow（ReviewFlow + SupabaseFlowPersistence）
   ├─ agents/       三个 CrewAI Agent + 答疑 Agent（延迟导入 crewai）
   ├─ models/       Pydantic 模型（大纲/试卷/批改/流程状态）
   ├─ auth/         Owner / Device Token / 资源归属校验
   ├─ database/     Repository（唯一碰表的地方）+ SQL 迁移
   └─ storage/      Supabase Storage 私有桶封装
```

**分层约束（很重要）**

| 层 | 允许 | 禁止 |
|---|---|---|
| `ui/` | 调用 services、读写 `st.session_state` | 拼 SQL、判定资源归属 |
| `services/` | 调 repository、Agent、Storage | 直接读 `st.session_state` |
| `agents/` | 纯文本 → Pydantic 对象 | 访问数据库 |
| `database/` | 表与 SQL | 业务规则 |

---

## 3. 目录结构

```
.
├── app.py                      # Streamlit 入口（身份门禁 → 聊天页）
├── requirements.txt
├── .streamlit/
│   ├── config.toml             # 主题 / 上传大小（可提交）
│   └── secrets.toml.example    # 配置模板（真实文件被 gitignore）
├── ui/
│   ├── chat.py                 # 主聊天页 + 阶段面板
│   ├── sidebar.py              # 会话/课件/设备/状态
│   ├── outline_view.py         # 大纲展示 + 开始测验
│   ├── quiz_view.py            # 答题表单
│   ├── report_view.py          # 成绩报告（含原题回顾）
│   ├── components.py           # 纯格式化函数 + 只读原题/成绩渲染（可离线测试）
│   ├── device_binding.py       # 绑定/初始化页 + 扫码入口（第二阶段）
│   ├── device_qr_binding.py    # 手机端扫码绑定页（第五阶段）
│   ├── device_management.py    # 设备管理 + 扫码绑定新设备（第二/五阶段）
│   └── auth_app.py             # 第二阶段验收入口（非主入口）
├── services/
│   ├── review_service.py       # 流程编排（Stage 0-6）
│   ├── grading_rules.py        # 客观题确定性评分
│   ├── recommendations.py      # 复习建议
│   ├── text_extraction.py      # PDF/DOCX/PPTX/文本抽取
│   ├── chat_service.py         # 会话与消息（带归属校验）
│   ├── file_service.py         # 课件上传/删除/重解析（预留式上传）
│   ├── storage_quota_service.py # 1 GB 项目容量：判定、预留、统计、格式化
│   ├── device_binding_service.py # 扫码绑定：票据、批准、领取设备
│   └── qr_service.py           # 二维码 PNG（未装 qrcode 时降级为链接）
├── flows/
│   ├── review_flow.py          # CrewAI Flow 状态机
│   └── supabase_persistence.py # Flow 状态落 Supabase
├── agents/
│   ├── crewai_runtime.py       # 环境适配 + LLM + JSON 解析
│   ├── outline_teacher.py
│   ├── examiner.py
│   ├── grading_teacher.py
│   └── qa_teacher.py           # 课件答疑
├── tasks/                      # 三个 Agent + 答疑的提示词构造
├── models/                     # Pydantic 输出模型
├── auth/                       # 身份与权限
├── database/
│   ├── schema.sql              # 第一阶段：6 张表 + 桶
│   ├── migrations/
│   │   ├── 0002_device_auth.sql
│   │   ├── 0003_review_flow.sql
│   │   ├── 0004_storage_quota.sql   # 容量预留表 + 用量/预留 RPC
│   │   └── 0005_device_qr_binding.sql # 扫码绑定票据表 + 原子领取 RPC
│   └── *_repository.py
├── storage/file_storage.py
├── tests/                      # 全部验收测试
└── legacy/simple_chat.py       # 第一阶段原型归档（不被引用）
```

---

## 4. 环境要求

- **Python 3.12**（推荐，Streamlit Cloud 上也选 3.12）
- `crewai` 要求 `>=3.10,<3.14`，**3.14 无法安装**
- 本地用 3.13 也可以（本项目在 3.13.13 上验证通过）

---

## 5. Supabase 配置（一次性）

1. 新建项目，记下 **Project URL** 与 **service_role / Secret key**
2. SQL Editor 依次执行（顺序不能颠倒，脚本幂等）：
   1. `database/schema.sql`（6 张表 + RLS + 私有桶 `study-materials`）
   2. `database/migrations/0002_device_auth.sql`（Owner Key / 设备字段）
   3. `database/migrations/0003_review_flow.sql`（复习流程字段 + `flow_states`）
   4. `database/migrations/0004_storage_quota.sql`（容量预留表 + 用量/预留函数）
   5. `database/migrations/0005_device_qr_binding.sql`（扫码绑定票据表 + 领取函数）
3. 确认 Storage 里 `study-materials` 是 **private**
4. 自检：

```sql
select table_name from information_schema.tables
 where table_schema='public'
   and table_name in ('owners','devices','chat_sessions','chat_messages',
                      'review_records','uploaded_files','flow_states',
                      'storage_reservations','device_bind_tickets');

-- 桶仍为 private、单文件上限 50MB
select id, public, file_size_limit from storage.buckets where id='study-materials';

-- 当前真实占用（应与 Storage 面板一致）
select * from public.storage_usage_total('study-materials');
```

> 未执行 `0004` 时，上传会被明确拒绝（提示“请先执行 0004_storage_quota.sql”），
> 不会出现绕过容量检查的写入。

---

## 6. Secrets 配置

复制模板并填真实值：

```bash
cp .streamlit/secrets.toml.example .streamlit/secrets.toml
```

```toml
SUPABASE_URL = "https://YOUR-PROJECT-REF.supabase.co"
SUPABASE_KEY = "sb_secret_..."          # 服务端密钥，绝不放前端
SUPABASE_BUCKET = "study-materials"
MAX_UPLOAD_MB = 50                      # 单文件上限（硬上限 50）
STORAGE_TOTAL_MB = 1024                 # 项目总容量 1 GB（应用级限制）

OPENAI_API_KEY = "sk-..."
OPENAI_MODEL = "deepseek-chat"
OPENAI_BASE_URL = "https://api.deepseek.com/v1"   # 官方 OpenAI 可留空

# 可选
# STORAGE_RESERVATION_TTL_SECONDS = 900   # 上传预留有效期
# STORAGE_USAGE_CACHE_SECONDS = 60        # 已用空间缓存
# APP_BASE_URL = "https://YOUR-APP.streamlit.app"  # 可选：覆盖自动推断的扫码地址
# BIND_TICKET_TTL_SECONDS = 300           # 二维码有效期（5 分钟）
# BIND_TICKET_ACTIVE_LIMIT = 3            # 同时未完成的二维码数量
# DEVICE_TOKEN_TTL_DAYS = 30
# AUTH_PERSISTENCE_MODE = "cookie"      # cookie | query | both
# AUTH_BOOTSTRAP_KEY = "首次初始化口令"
# CREWAI_DATA_DIR = "./.crewai-data"
```

> `.streamlit/secrets.toml` 与 `.env` 都已在 `.gitignore` 中。

### 存储容量说明（重要）

| 项 | 值 | 来源 |
|---|---|---|
| 桶 | `study-materials`（private，全项目唯一） | Supabase |
| 单文件上限 | 50 MB | `MAX_UPLOAD_MB` + 桶 `file_size_limit` + Streamlit `maxUploadSize` |
| 项目总容量 | 1 GB | `STORAGE_TOTAL_MB`（**应用级限制**） |
| 已用空间 | Storage 真实对象字节数 | `storage_usage_total()` 统计 `storage.objects` |

- **1 GB 是本应用自己执行的额度，不是 Supabase 官方配额**；10 个 Bucket 之类
  “增加配额”的说法不成立，本项目只用一个桶。
- 上传流程：校验 50 MB → 数据库原子**预留** → 上传 → 写元数据 → 提交预留；
  任一步失败都会删除对象并释放预留，不留孤儿文件与错误记录。
- 并发上传时，先预留者胜出，后到者会看到“已用 + 预留”超出 1 GB 而被拒绝；
  进程中断遗留的预留 15 分钟（可配）后自动回收。
- 删除课件：先删 Storage 对象并确认，成功后才删元数据；Storage 删除失败会
  **保留记录**并提示重试，避免“对象在、记录没了”。

---

## 7. 本地运行

```bash
python -m venv .venv
.venv\Scripts\activate            # Windows
pip install -r requirements.txt

cp .streamlit/secrets.toml.example .streamlit/secrets.toml   # 填值
streamlit run app.py
```

首次打开：创建 Owner → 复制 Owner Key → 绑定当前设备 → 进入聊天页。

手机测试（同一 Wi-Fi）：

```bash
streamlit run app.py --server.address 0.0.0.0
# 手机访问 http://<电脑局域网IP>:8501
# 扫码绑定无需额外配置：会自动使用你当前访问的地址（localhost 会自动换成局域网 IP）
```

### 扫码绑定新设备

1. 在**已登录的电脑**上打开侧边栏 → 「🔐 设备管理」→「📱 扫码绑定新设备」→ **生成二维码**
2. 手机相机扫码（或直接打开页面上的链接）
3. 手机端确认「即将绑定到」的 Owner，填写设备名，点 **确认绑定这台设备**
4. 回到电脑，在申请卡片里核对设备名与 User-Agent，点 **✅ 批准**
5. 手机自动收到新凭证并进入聊天页；此后两台设备共用同一个 Owner 的数据

要点：

- **应用地址自动推断**：默认直接使用你当前浏览器访问的地址（Cloud 即正式域名，局域网即电脑 IP）；
  本地用 `localhost` 打开时会自动换成电脑的局域网 IP。**无需配置 `APP_BASE_URL`**，
  仅在自动推断不符合预期时才用它覆盖。
- 二维码**只**包含一次性票据（`bt_` 前缀），不含 Owner Key，也不含任何 Device Token
- 票据 5 分钟过期、只能用一次；电脑可随时「拒绝 / 取消 / 撤销批准」
- 手机领取 Token 还需要只存在于本浏览器会话的 claim secret；刷新丢失时会**失败关闭**，需重新扫码
- 新设备拿到的是**独立** Device Token；在「已绑定设备」里撤销后立即失效，
  同时会作废该设备发起的未完成二维码
- 未安装 `qrcode` 时不会生成图片，页面改为直接显示可复制的链接，功能不受影响

---

## 8. 部署到 Streamlit Community Cloud

1. 代码推到 GitHub（确认没有提交 `secrets.toml`）
2. 打开 <https://share.streamlit.io> → **Create app**
3. 选择仓库 / 分支 / 入口 `app.py`
4. **Advanced settings**：
   - **Python version 选 3.12**（3.14 装不了 crewai，会直接构建失败）
   - Secrets 粘贴第 6 节内容
5. Deploy，观察构建日志：应出现 `Successfully installed crewai-...`
6. 部署完成后，第一台设备用 Owner Key 绑定；手机输入同一个 Owner Key 即可共享数据

**依赖变更后**：改 `requirements.txt` 并 push，Cloud 会自动重装；若没触发，用 **Manage app → Reboot**。彻底重建用 Delete + 重新 Create。

---

## 9. 测试

```bash
python -m tests.test_storage          # 第一阶段：存储
python -m tests.test_database         # 第一阶段：数据库
python -m tests.test_owner            # 第二阶段：Owner Key
python -m tests.test_device_binding   # 第二阶段：多设备
python -m tests.test_device_revocation
python -m tests.test_data_isolation
python -m tests.test_outline_agent    # 第三阶段：Agent（离线）
python -m tests.test_exam_agent
python -m tests.test_grading_agent
python -m tests.test_review_flow      # 第三阶段：Flow（真实 DB）
python -m tests.test_flow_recovery
python -m tests.test_exam_snapshot    # 第五阶段：提交后原题快照（真实 DB）
python -m tests.test_storage_quota    # 第四阶段：单桶 1 GB 容量（真实 DB，需 0004）
python -m tests.test_storage_quota_unit  # 第四阶段：容量纯逻辑（离线）
python -m tests.test_qr_binding       # 第五阶段：扫码绑定（真实 DB，需 0005）
python -m tests.test_qr_token_offline # 第五阶段：票据/链接纯逻辑（离线）
python -m tests.test_ui_services      # 第四阶段：服务层
python -m tests.test_app_smoke        # 第四阶段：AppTest 冒烟
```

- 所有测试**只用测试 Owner**（随机 UUID），结束会清理自己创建的数据
- Agent 测试用**假 LLM runner**，零 API 调用；想验证真实模型：`RUN_LIVE_LLM=1 python -m tests.test_outline_agent`
- 清理第一阶段残留：`python -m tests.cleanup_test_data`

---

## 10. 故障排查

| 现象 | 原因 | 处理 |
|---|---|---|
| `No module named 'supabase'` / `'crewai'` | 依赖没装 | `pip install -r requirements.txt` |
| Cloud 构建报 `No matching distribution found for crewai` | Python 3.14 | Advanced settings 改 3.12，删应用重建 |
| `column ... does not exist` | 迁移没跑 | 依次执行 0002、0003 |
| 上传提示「请先执行 0004_storage_quota.sql」 | 容量函数/表不存在 | 执行 `database/migrations/0004_storage_quota.sql` |
| 扫码提示「请先执行 0005_device_qr_binding.sql」 | 票据表/函数不存在 | 执行 `database/migrations/0005_device_qr_binding.sql` |
| 扫码后手机打开是空白页 | 手机与电脑不在同一网络 | 本地测试用同一 Wi-Fi；Cloud 部署不会出现此问题 |
| 提示「自动识别到的地址是 localhost」 | 本地访问且探测不到局域网 IP | 用 `http://<电脑局域网IP>:8501` 打开本站后再生成二维码 |
| 手机一直「等待电脑批准」 | 电脑上还没点批准 | 在设备管理里点「批准」；二维码过期则重新生成 |
| 手机提示「申请凭证已丢失」 | 刷新/换浏览器导致 claim secret 丢失 | 电脑上取消这次绑定，重新扫码 |
| 扫码时不能生成二维码图片 | 未安装 `qrcode` | `pip install "qrcode[pil]"`；不装也可以直接用链接绑定 |
| 上传提示「项目存储空间不足」 | 已用接近 1 GB | 在侧边栏「已上传课件」删除不需要的课件 |
| 空间显示与实际不符 | 缓存 60 秒 | 刷新页面，或调小 `STORAGE_USAGE_CACHE_SECONDS` |
| 表/桶不存在 | `schema.sql` 没跑 | 执行 `database/schema.sql` |
| 上传成功但大纲生成失败 | LLM 未配置或代理不支持 | 检查 `OPENAI_*`；看日志里的模型报错 |
| 刷新后掉登录 / 每次都要点「改用链接模式」 | Chrome 拦截了第三方 Cookie（Streamlit Cloud 页面运行在跨站 iframe 中） | **已自动处理**：绑定成功后同时写入 Cookie 与地址栏凭证，Cookie 不可用时自动走链接模式。若无 URL 凭证，重新输入 Owner Key 绑定即可；也可设 `AUTH_PERSISTENCE_MODE="both"` |
| 「设备已被撤销」 | 在别的设备上撤销了 | 用 Owner Key 重新绑定 |
| 批改显示 0 分且提示人工复核 | 模型输出非法 JSON | 重试；或降温度 |
| `PermissionError: ...\CrewAI` | 只读 HOME | 设 `CREWAI_DATA_DIR=./.crewai-data` |
| 控制台刷 `gbk codec` | Windows 终端编码 | 已在 `prepare_environment()` 自动处理 |
| 手机打不开 | 不在同一网络/防火墙 | 用局域网 IP；或直接部署到 Cloud 用域名访问 |

---

## 11. 安全说明

- **RLS 不约束 service_role**：数据隔离靠服务端 `owner_id` 过滤 + `auth/guards.py` 的资源归属校验
- **owner_id 只来自设备 Token 解析**，前端传入会被 `reject_foreign_owner()` 拒绝
- **设备 Token 只存 sha256**，数据库 CHECK 强制 64 位十六进制
- **公开卷白名单导出**：`ExamPublicData.to_public_dict()` 是唯一对外出口；提交后回看原题同样只读这一出口，UI 永远拿不到内部试卷对象
- Cookie 无法 HttpOnly（Streamlit 限制），因此 Token 支持随时撤销、有 `dt_` 前缀便于泄漏排查
- 首次初始化建议设置 `AUTH_BOOTSTRAP_KEY`，避免"第一个访客成为 Owner"
- **容量统计与记账只在服务端**：`storage_usage_total()` 等函数只授予 `service_role`，
  `storage_reservations` 开启 RLS 且回收 `anon`/`authenticated` 全部权限
- **容量预留带 TTL**：崩溃的上传不会永久占用额度；所有删除/提交操作都带预留 id，幂等
- **扫码票据**：`device_bind_tickets` 只存 `bt_` 票据与 `bc_` claim 的 sha256；
  二维码不含 Owner Key / Device Token；5 分钟过期、一次性使用；
  **必须由已认证的电脑批准**，且领取 Token 需手机会话内的 claim secret（防截图转发）
- **新设备独立 Token**：不会复用发起设备的 Token；撤销即时生效并作废其发起的票据

---

## 12. 已知限制

- 长课件（>2.4 万字符）在做大纲时会被截断，未实现分块检索（pgvector）
- 一次会话里有多份试卷（重练新建记录）；主界面显示**最近一次**，其它次通过「测验记录」下拉只读回看
- **项目容量 1 GB 是应用级限制**，Supabase 官方配额可能与之不同，以 Dashboard 的 Usage 为准
- 已用空间缓存 60 秒（`STORAGE_USAGE_CACHE_SECONDS`），上传/删除后会被主动失效
- 递归列举兜底路径单层每页 100 条、最多 200 页；正常容量下不会触发上限
- Streamlit Cloud 免费实例有内存/CPU 上限，超长课件与多 Agent 调用可能触发限流
- 答疑是"全文塞上下文"，不是 RAG
