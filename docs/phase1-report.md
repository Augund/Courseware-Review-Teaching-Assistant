# 阶段交接报告 · Phase 1（试卷题目持久化修复）

- 阶段：第一阶段 —— 提交答案后仍可查看原题目
- 状态：**已完成，等待确认后再进入 Phase 2**
- 数据库迁移：**无（本阶段不需要任何 SQL Migration）**
- 已完成日期：2026-12-14

---

## 1. 问题定位（审查结论回顾）

数据层其实没有丢失题目：`generate_exam()` 已把试卷写入
`review_records.public_exam_data`、`exam_questions`、`flow_state`。
真正的问题是两个：

1. **UI 分支错误**：`RECOMMENDATION` / `COMPLETED` 只调用 `render_report()`，
   而它只显示“你的答案 / 标准答案 / 批改说明”，**不显示题干与选项**；
   `GRADING` / `FAILED` 阶段更是只显示一句提示，题目完全消失。
2. **retake 覆盖旧卷**：`retake()` / `retake_weak()` 在**同一条 review 记录**上
   重新出题，覆盖 `public_exam_data`、`user_answers`、`grading_results`。

---

## 2. 修改与新增的文件

| 文件 | 类型 | 修改目的 |
|---|---|---|
| `services/review_service.py` | 修改 | ① `generate_exam()` 增加防覆盖保护（内存态 + 数据库行双重判断）；② `retake()` / `retake_weak()` 改为 `_start_new_attempt()`，**新建 `review_records` 行**，`attempt_no+1`，旧记录一个字段都不写；③ 新增 `list_attempts()` / `summarize()` / `load_attempt()`；④ 新增模块函数 `public_exam_snapshot()`、`graded_answers()`、`to_public_report()`，全部只走公开白名单；⑤ `_rebuild_from_row()` 回退路径补回 `weak_knowledge_points` 与 `recommendations` |
| `database/review_repository.py` | 修改 | 新增 `attempt_summary()`：把一条 review 压成列表项（**不含任何题目内容**），供历史测验下拉使用 |
| `models/flow_state.py` | 修改 | `to_record_payload()` 的建议优先取 `grading_results.recommendations`，与 `recommend()` 后的状态保持一致 |
| `ui/components.py` | 修改 | 新增纯函数 `build_question_review_rows()`（公开题 + 用户答案 + 批改结果合并）、`format_attempt_label()`；新增只读渲染 `render_question_review()` 与 `render_report_view()`；HTML 退化为纯文本块，不使用 `unsafe_allow_html` |
| `ui/report_view.py` | 重写 | 改为薄适配层：接收 `to_public_report()` 的字典，合并成逐题回顾行后交给 `render_report_view()`；保留对旧 `GradingReport` 入参的兼容 |
| `ui/chat.py` | 修改 | ① 新增 `GRADING` 分支：显示完整原题 + 用户答案（**不显示答案**）；② `COMPLETED/RECOMMENDATION` 改为渲染原题回顾；③ `FAILED` 分支可展开查看原题与已提交答案；④ 新增「测验记录」下拉，可只读回看旧试卷；⑤ 重练后把视图切到新测验；⑥ 修正聊天命令关键词优先级（“错题重练”不再被普通重练抢走） |
| `README.md` | 修改 | 更新能力概览、目录说明、测试命令、已知限制、安全说明 |
| `tests/test_exam_snapshot.py` | **新增** | Phase 1 专项验收（离线 + 真实 Supabase） |
| `tests/test_ui_services.py` | 修改 | retake 断言改为“新建 record”，新增历史列表与二次出题拒绝断言 |
| `tests/test_flow_recovery.py` | 修改 | 新增“重练新建记录、旧卷与旧成绩不变”断言 |

**未修改**：`agents/`、`flows/`、`tasks/`、所有 SQL 文件、`database/schema.sql` 与既有 Migration。
（`git diff -- database/schema.sql database/migrations/` 为空。）

---

## 3. SQL Migration 与数据库操作

**本阶段不需要新增或执行任何 SQL Migration。**

理由：

- `public_exam_data`、`exam_questions`、`user_answers`、`grading_results`、
  `weak_knowledge_points`、`recommendations`、`flow_state` 已由 `0003_review_flow.sql` 建好；
- `attempt_no` 存在 `flow_state` 快照里，不新增列；
- 历史测验列表复用现有 `review_records` 行，不需要新表。

**需要在数据库上执行的操作：无。**

（只读核查：当前库中既有的那条 `completed` 记录字段齐全，无需补数据。）

---

## 4. 测试文件与真实运行结果

### 4.1 Phase 1 专项（新增）

```bash
python -m tests.test_exam_snapshot
```

**结果：93/93 通过，0 失败**

覆盖：

| 验收点 | 结果 |
|---|---|
| 开始测验并生成试卷（5 题、选择题选项完整） | PASS |
| 提交前公开快照不含 `standard_answer` / `grading_rubric` | PASS |
| 提交答案后题目快照**逐字未变** | PASS |
| 批改中（grading 阶段）仍能拿到全部原题与用户答案，且不显示答案 | PASS |
| 批改完成后 5 道题全部可回顾，每题显示得分 | PASS |
| 各题得分与题号一一对应（10/0/10/10/6） | PASS |
| 用户答案与批改结果一致 | PASS |
| 刷新（全新 service 实例）后题干、选项、答案、百分制不变 | PASS |
| `flow_state` 缺失时的列拼装回退路径仍恢复原题、薄弱点、建议 | PASS |
| 重新打开历史会话后定位到同一次测验且原题仍在 | PASS |
| 历史测验摘要不泄露题目内容 | PASS |
| `retake()` 返回新 `review_id`，`attempt_no=2` | PASS |
| 旧记录的题目快照、答案、批改结果、阶段、`updated_at` 全部未变 | PASS |
| 历史测验变为 2 条且最新在前；旧测验仍可按 id 只读打开 | PASS |
| `retake_weak()` 同样新建记录（`attempt_no=3`），第 2 次测验未被覆盖 | PASS |
| 跨 Owner 无法 `load_attempt()` / `list_attempts()` | PASS |
| 清理测试数据（owner 已删净） | PASS |

### 4.2 回归测试（真实运行）

| 命令 | 结果 |
|---|---|
| `python -m tests.test_review_flow` | 46/46 通过 |
| `python -m tests.test_flow_recovery` | 33/33 通过 |
| `python -m tests.test_ui_services` | 52/52 通过 |
| `python -m tests.test_app_smoke` | 7/7 通过 |
| `python -m tests.test_exam_agent` | 26/26 通过 |
| `python -m tests.test_grading_agent` | 44/44 通过 |
| `python -m tests.test_outline_agent` | 23/23 通过 |
| `python -m tests.test_storage` | 36/36 通过 |
| `python -m tests.test_data_isolation` | 30/30 通过 |
| `python -m tests.test_device_binding` | 34/34 通过 |
| `python -m tests.test_device_revocation` | 33/33 通过 |
| `python -m tests.test_owner` | 16/17 通过，1 跳过，0 失败 |
| `python -m tests.test_database` | **32/33 通过，1 失败（改动前即存在，见下）** |

### 4.3 UI 渲染实测（真实数据库、零 LLM 调用）

用临时测试 Owner 构造“已提交未批改 / 已完成 / 重练后”三种状态，调用
`ui.chat._render_stage()`：

```
grading render OK
completed render OK
with-history render OK, attempts = 2
cleaned owner: True
```

三个分支均无异常；测试 Owner 数据已清理。

### 4.4 已存在但与本阶段无关的失败

`tests.test_database` → `update_session 禁止改 owner_id`：
`TypeError: update_session() got multiple values for argument 'owner_id'`。

- 用 `git stash` 回退本次全部改动后重跑，**同样失败**，确认是既有问题；
- 原因是测试写成 `chat.update_session(session_id, TEST_OWNER, **{"owner_id": ...})`，
  Python 在进入函数前就因重复实参抛 `TypeError`，属于**测试写法问题**，不是业务缺陷；
- 不在本阶段范围内，未修改。若需要，可在后续阶段顺手修测试。

运行环境提示：Windows 下需设置 `CREWAI_DATA_DIR=./.crewai-data`（README 已有说明），
否则 crewai 会尝试写 `%LOCALAPPDATA%\crewai\credentials` 而报 `PermissionError`。

---

## 5. 行为变化与兼容性

1. **接口变化（向后兼容）**：`retake()` / `retake_weak()` 的返回值语义从
   “同一个 review_id 的新状态”变为“新 review 的状态”。调用方只需用返回值，
   `ui/chat.py` 已按此更新并 `st.rerun()`。
2. **新增约束**：同一 `review_id` 不能二次 `generate_exam()`；历史上若有流程
   试图在同一 review 上重出题，会收到明确的 `StageError` 提示。
3. **旧数据兼容**：历史记录（含当前库中那条 `completed`）无需迁移，
   `to_public_report()` 与列拼装回退路径均可正常渲染。
4. **公开/内部分离未变**：UI 只接收 `ExamPublicData.to_public_dict()` 与
   `graded_answers()` 的白名单字段，Streamlit 从未接触 `ExamInternalData`。

---

## 6. 尚未解决的问题 / 已知限制

1. **`tests.test_database` 的 1 个既有失败**（见 4.4），与本次改动无关，未修。
2. **历史测验下拉在“只有 1 次测验且就是当前记录”时隐藏**，避免占版面；
   有多份时才会出现。
3. **`conftest`/pytest 未引入**：项目沿用自定义 `Harness` 脚本测试，本阶段保持该风格。
4. **`ui/report_view.py` 的重写没有独立的 UI 快照测试**：本轮用真实渲染冒烟覆盖，
   若后续需要像素级回归，建议引入 Streamlit `AppTest` 登录态注入。
5. **本地 Python 为 3.13.13**，未在 3.12 上实跑；所用 API 均为基础语法，风险低。

---

## 7. 建议的下一步（等待确认）

按既定顺序进入 **Phase 2：单 Bucket（`study-materials`）1 GB 项目容量管理**：

- 单文件上限 50 MB（数据库已正确，需把代码默认值与 Streamlit 上传上限对齐）；
- 新增 `0004_storage_quota.sql`：`storage_reservations` 表 + 存储用量 RPC + 原子预留 RPC；
- 元数据写入顺序采用**方案 B**（先预留 → 上传 → 写元数据，失败删对象）；
- “已用空间”以 **Storage 真实对象统计**为准（方案 A）。

**请确认 Phase 1 验收结果后，我再开始 Phase 2 的代码实现。**
