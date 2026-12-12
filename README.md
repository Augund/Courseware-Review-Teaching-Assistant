# 个人 AI 复习 Agent

一个部署在 **Streamlit Community Cloud** 上的个人复习助手：上传课件 → AI 整理大纲 → 自动出题 → 作答 → 批改给分 → 薄弱点与复习建议。所有数据存在 **Supabase**（PostgreSQL + 私有 Storage），手机和电脑访问同一个网址、同一个 Owner，共享聊天记录、课件与测验结果。

---

## 1. 能力概览

- **课件上传**：PDF / DOCX / PPTX / TXT / MD，存 Supabase 私有桶，不落 Streamlit 本地磁盘
- **多设备统一身份**：Owner ID + Owner Key + 独立设备 Token（Cookie 持久化，可随时撤销）
- **三个 CrewAI Agent**：Outline Teacher（大纲）、Examiner（出题）、Grading Teacher（批改）
- **CrewAI Flow**：6 阶段状态机，状态落 Supabase，刷新/重启不丢进度
- **公开卷 / 内部卷分离**：标准答案与评分规则永不进入前端数据结构
- **百分制**：实际得分 / 原始总分 × 100，分数由代码重算，不采信模型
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
│   ├── report_view.py          # 成绩报告
│   ├── components.py           # 纯格式化函数（可离线测试）
│   ├── device_binding.py       # 绑定/初始化页（第二阶段）
│   ├── device_management.py    # 设备管理（第二阶段）
│   └── auth_app.py             # 第二阶段验收入口（非主入口）
├── services/
│   ├── review_service.py       # 流程编排（Stage 0-6）
│   ├── grading_rules.py        # 客观题确定性评分
│   ├── recommendations.py      # 复习建议
│   ├── text_extraction.py      # PDF/DOCX/PPTX/文本抽取
│   ├── chat_service.py         # 会话与消息（带归属校验）
│   ├── file_service.py         # 课件上传/删除/重解析
│   └── review_service.py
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
│   │   └── 0003_review_flow.sql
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
3. 确认 Storage 里 `study-materials` 是 **private**
4. 自检：

```sql
select table_name from information_schema.tables
 where table_schema='public'
   and table_name in ('owners','devices','chat_sessions','chat_messages',
                      'review_records','uploaded_files','flow_states');
select id, public from storage.buckets where id='study-materials';
```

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
MAX_UPLOAD_MB = 25

OPENAI_API_KEY = "sk-..."
OPENAI_MODEL = "deepseek-chat"
OPENAI_BASE_URL = "https://api.deepseek.com/v1"   # 官方 OpenAI 可留空

# 可选
# DEVICE_TOKEN_TTL_DAYS = 30
# AUTH_PERSISTENCE_MODE = "cookie"      # cookie | query | both
# AUTH_BOOTSTRAP_KEY = "首次初始化口令"
# CREWAI_DATA_DIR = "./.crewai-data"
```

> `.streamlit/secrets.toml` 与 `.env` 都已在 `.gitignore` 中。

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
```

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
| 表/桶不存在 | `schema.sql` 没跑 | 执行 `database/schema.sql` |
| 上传成功但大纲生成失败 | LLM 未配置或代理不支持 | 检查 `OPENAI_*`；看日志里的模型报错 |
| 刷新后掉登录 | 浏览器拒 Cookie | 绑定页点「改用链接模式」，或设 `AUTH_PERSISTENCE_MODE="both"` |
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
- **公开卷白名单导出**：`ExamPublicData.to_public_dict()` 是唯一对外出口
- Cookie 无法 HttpOnly（Streamlit 限制），因此 Token 支持随时撤销、有 `dt_` 前缀便于泄漏排查
- 首次初始化建议设置 `AUTH_BOOTSTRAP_KEY`，避免"第一个访客成为 Owner"

---

## 12. 已知限制

- 长课件（>2.4 万字符）在做大纲时会被截断，未实现分块检索（pgvector）
- 一次只有一个活动复习记录参与 UI；`review_records` 保留全部历史
- Streamlit Cloud 免费实例有内存/CPU 上限，超长课件与多 Agent 调用可能触发限流
- 答疑是"全文塞上下文"，不是 RAG
