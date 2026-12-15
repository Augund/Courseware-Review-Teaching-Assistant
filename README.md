# Personal AI Study Review Agent

A personal study assistant deployed on **Streamlit Community Cloud**: upload courseware → click **▶️ Start** in the chat → AI organizes an outline and generates quiz questions (default 5) → you answer → grading and scores → weak points and study recommendations. All data lives in **Supabase** (PostgreSQL + private Storage); phone and desktop use the same URL and the same Owner, sharing chat history, courseware, and quiz results.

> Uploading a file only **saves** and links it to the current conversation. Nothing is generated automatically: the outline and quiz are created only after you click the **▶️ Start** button in the chat area. If no model key is configured, the page shows a setup prompt and the courseware stays saved; after setting `OPENAI_API_KEY` / `OPENAI_MODEL` in Secrets, click the same button to continue.
>
> **Use already uploaded courseware**: when the current conversation has no courseware linked yet (or a review was started without one), the chat area shows a **📂 Use uploaded courseware** card. Pick one of your uploaded files (single choice; name · size · parsed state) and click **▶️ Select courseware and start review** — the chosen file is bound to the conversation and the review (outline → quiz) starts. With no uploaded courseware at all, the card shows an empty-state hint and an **Open upload area** button. The card never appears again once a file is bound (the binding is persisted on the review record). To attach a file to a conversation, that means upload it in the `📤 Upload courseware` area (there is no drag-and-drop).

---

## 1. Capability overview


- **Courseware upload**: PDF / DOCX / PPTX / TXT / MD, stored in a private Supabase bucket, never on the local Streamlit disk — from the chat's `📤 Upload courseware` area (links the file to the current conversation) or from the sidebar's `📂 Manage Database File`
- **Project capacity management**: a single bucket `study-materials`, total capacity 1 GB, per-file limit 50 MB; checked before upload, concurrently reserved, reclaimed immediately on delete; the sidebar's `📂 Manage Database File` block shows used / remaining (the storage panel was moved out of the courseware list into this block)
- **Sidebar courseware areas**: `📎 This session uploaded courseware` lists the files of the current session (read-only list, same rendering as before); `📂 Manage Database File` (collapsible) provides upload, delete (with confirmation; Storage object first, then metadata, then the storage panel refreshes) for all files of the Owner, and the 💾 Storage capacity panel
- **Session rename**: the sidebar's `✏️ Rename session` block lets you rename the current session; the new name is saved to Supabase via `chat_service.rename_session`, and the chat header (and the session list) shows it after the rerun
- **Unified identity across devices**: Owner ID + Owner Key + independent Device Token (persisted in a Cookie, revocable at any time)
- **Scan-to-bind a new device**: the desktop generates a one-time QR code, the phone scans and submits a request, and after **desktop approval** the phone gets its own Device Token
- **Three CrewAI Agents**: Outline Teacher (outline), Examiner (questions), Grading Teacher (grading)
- **CrewAI Flow**: a 6-stage state machine whose state is persisted to Supabase, so progress survives refresh/restart
- **Public / internal exam separation**: standard answers and grading rubrics never enter front-end data structures
- **100-point scale**: awarded marks / raw total × 100; scores are recomputed by code and the model's total is never trusted
- **Original questions remain viewable**: the exam is persisted as an immutable snapshot on generation; after submitting, grading, refreshing, or reopening a past session you can still see each question's text, options, your answer, and its marks
- **Retakes do not overwrite**: generating a new quiz / mistake practice creates a **new quiz record**; the old paper and score are kept and can be reviewed in "Quiz history"
- **Mistake practice**: builds a sub-outline containing only the weak knowledge points, then generates questions from it


---

## 2. Architecture

```
Streamlit (app.py)
   │
   ├─ ui/           rendering layer: chat, quiz, report, sidebar, device management, binding page
   ├─ services/     business layer: flow orchestration, grading rules, recommendations, upload, Q&A
   │     └── flows/  CrewAI Flow (ReviewFlow + SupabaseFlowPersistence)
   ├─ agents/       three CrewAI Agents + tutor Agent (lazy import of crewai)
   ├─ models/       Pydantic models (outline/quiz/grading/flow state)
   ├─ auth/         Owner / Device Token / resource ownership checks
   ├─ database/     Repository (the only place touching tables) + SQL migrations
   └─ storage/      Supabase Storage private bucket wrapper
```

**Layering constraints (important)**

| Layer | Allowed | Forbidden |
|---|---|---|
| `ui/` | call services, read/write `st.session_state` | build SQL, decide resource ownership |
| `services/` | call repositories, Agents, Storage | read `st.session_state` directly |
| `agents/` | plain text → Pydantic objects | access the database |
| `database/` | tables and SQL | business rules |

---

## 3. Directory structure

```
.
├── app.py                      # Streamlit entry point (identity gate → chat page)
├── requirements.txt
├── .streamlit/
│   ├── config.toml             # theme / upload size (committable)
│   └── secrets.toml.example    # config template (the real file is gitignored)
├── ui/
│   ├── chat.py                 # main chat page + stage panel
│   ├── sidebar.py              # sessions/courseware/device/status
│   ├── outline_view.py         # outline display + start quiz
│   ├── quiz_view.py            # quiz answer form
│   ├── report_view.py          # score report (with original question review)
│   ├── components.py           # pure formatting functions + read-only question/score rendering (testable offline)
│   ├── device_binding.py       # binding/initialization page + scan entry (Phase 2)
│   ├── device_qr_binding.py    # phone-side scan binding page (Phase 5)
│   ├── device_management.py    # device management + bind new device by QR code (Phases 2/5)
│   └── auth_app.py             # Phase 2 acceptance entry (not the main entry)
├── services/
│   ├── review_service.py       # flow orchestration (Stages 0-6)
│   ├── grading_rules.py        # deterministic grading of objective questions
│   ├── recommendations.py      # study recommendations
│   ├── text_extraction.py      # PDF/DOCX/PPTX/text extraction
│   ├── chat_service.py         # sessions and messages (with ownership checks)
│   ├── file_service.py         # courseware upload/delete/re-extract (reservation-based upload)
│   ├── storage_quota_service.py # 1 GB project capacity: decision, reservation, statistics, formatting
│   ├── device_binding_service.py # QR binding: tickets, approval, claiming a device
│   └── qr_service.py           # QR PNG (falls back to a link when qrcode is not installed)
├── flows/
│   ├── review_flow.py          # CrewAI Flow state machine
│   └── supabase_persistence.py # Flow state persisted to Supabase
├── agents/
│   ├── crewai_runtime.py       # environment adaptation + LLM + JSON parsing
│   ├── outline_teacher.py
│   ├── examiner.py
│   ├── grading_teacher.py
│   └── qa_teacher.py           # courseware Q&A
├── tasks/                      # prompt construction for the three Agents + Q&A
├── models/                     # Pydantic output models
├── auth/                       # identity and permissions
├── database/
│   ├── schema.sql              # Phase 1: 6 tables + bucket
│   ├── migrations/
│   │   ├── 0002_device_auth.sql
│   │   ├── 0003_review_flow.sql
│   │   ├── 0004_storage_quota.sql   # capacity reservation table + usage/reservation RPCs
│   │   └── 0005_device_qr_binding.sql # scan binding ticket table + atomic claim RPC
│   └── *_repository.py
├── storage/file_storage.py
├── tests/                      # all acceptance tests
└── legacy/simple_chat.py       # Phase 1 prototype archive (not referenced)
```

---

## 4. Environment requirements

- **Python 3.12** (recommended; also pick 3.12 on Streamlit Cloud)
- `crewai` requires `>=3.10,<3.14`; **3.14 cannot install it**
- Local 3.13 also works (this project was verified on 3.13.13)

---

## 5. Supabase configuration (one-time)

1. Create a project and note the **Project URL** and **service_role / Secret key**
2. Run the following in order in the SQL Editor (order matters; scripts are idempotent):
   1. `database/schema.sql` (6 tables + RLS + private bucket `study-materials`)
   2. `database/migrations/0002_device_auth.sql` (Owner Key / device columns)
   3. `database/migrations/0003_review_flow.sql` (review flow columns + `flow_states`)
   4. `database/migrations/0004_storage_quota.sql` (capacity reservation table + usage/reservation functions)
   5. `database/migrations/0005_device_qr_binding.sql` (scan binding ticket table + claim function)
3. Confirm `study-materials` in Storage is **private**
4. Self-check:

```sql
select table_name from information_schema.tables
 where table_schema='public'
   and table_name in ('owners','devices','chat_sessions','chat_messages',
                      'review_records','uploaded_files','flow_states',
                      'storage_reservations','device_bind_tickets');

-- bucket still private, per-file limit 50MB
select id, public, file_size_limit from storage.buckets where id='study-materials';

-- current real usage (should match the Storage panel)
select * from public.storage_usage_total('study-materials');
```

> Without `0004`, uploads are rejected with a clear message ("please run 0004_storage_quota.sql first"),
> so there is no way to bypass the capacity check.

---

## 6. Secrets configuration

Copy the template and fill in real values:

```bash
cp .streamlit/secrets.toml.example .streamlit/secrets.toml
```

```toml
SUPABASE_URL = "https://YOUR-PROJECT-REF.supabase.co"
SUPABASE_KEY = "sb_secret_..."          # server-side key; never expose to the front end
SUPABASE_BUCKET = "study-materials"
MAX_UPLOAD_MB = 50                      # per-file limit (hard limit 50)
STORAGE_TOTAL_MB = 1024                 # total project capacity 1 GB (application-level limit)

OPENAI_API_KEY = "sk-..."
OPENAI_MODEL = "deepseek-chat"
OPENAI_BASE_URL = "https://api.deepseek.com/v1"   # may be left empty for the official OpenAI API

# Optional
# STORAGE_RESERVATION_TTL_SECONDS = 900   # upload reservation lifetime
# STORAGE_USAGE_CACHE_SECONDS = 60        # used-space cache
# APP_BASE_URL = "https://YOUR-APP.streamlit.app"  # optional: override the auto-inferred scan URL
# BIND_TICKET_TTL_SECONDS = 300           # QR code lifetime (5 minutes)
# BIND_TICKET_ACTIVE_LIMIT = 3            # number of concurrent unfinished QR codes
# DEVICE_TOKEN_TTL_DAYS = 30
# AUTH_PERSISTENCE_MODE = "cookie"      # cookie | query | both
# AUTH_BOOTSTRAP_KEY = "first-time initialization passphrase"
# CREWAI_DATA_DIR = "./.crewai-data"
```

> Both `.streamlit/secrets.toml` and `.env` are already in `.gitignore`.

### Storage capacity notes (important)

| Item | Value | Source |
|---|---|---|
| Bucket | `study-materials` (private, the only bucket in the project) | Supabase |
| Per-file limit | 50 MB | `MAX_UPLOAD_MB` + bucket `file_size_limit` + Streamlit `maxUploadSize` |
| Total project capacity | 1 GB | `STORAGE_TOTAL_MB` (**application-level limit**) |
| Used space | Real Storage object bytes | `storage_usage_total()` counts `storage.objects` |

- **1 GB is a quota enforced by this app itself, not a Supabase official quota**; claims like "10 buckets to get more quota"
  do not apply — this project uses only one bucket.
- Upload flow: validate 50 MB → atomic database **reservation** → upload → write metadata → commit reservation;
  any failed step deletes the object and releases the reservation, leaving no orphan files or bad records.
- Under concurrent uploads, whoever reserves first wins; later requests see "used + reserved" exceeding 1 GB and are rejected;
  reservations left by an interrupted process are reclaimed automatically after 15 minutes (configurable).
- Deleting courseware: delete the Storage object first and confirm; delete metadata only on success; a Storage delete failure
  **keeps the record** and prompts a retry, avoiding "object exists, record gone".

---

## 7. Running locally

```bash
python -m venv .venv
.venv\Scripts\activate            # Windows
pip install -r requirements.txt

cp .streamlit/secrets.toml.example .streamlit/secrets.toml   # fill in values
streamlit run app.py
```

First visit: create an Owner → copy the Owner Key → bind this device → enter the chat page.

Phone testing (same Wi-Fi):

```bash
streamlit run app.py --server.address 0.0.0.0
# open http://<computer LAN IP>:8501 on the phone
# QR binding needs no extra configuration: it automatically uses the address you are currently visiting (localhost is replaced with the LAN IP)
```

### Scan-to-bind a new device

1. On an **already signed-in desktop**, open the sidebar → "🔐 Device management" → "📱 Bind a new device by QR code" → **Generate QR code**
2. Scan with the phone camera (or open the link shown on the page directly)
3. On the phone, confirm the Owner you are "binding to", enter a device name, and click **Bind this device**
4. Back on the desktop, check the device name and User-Agent in the request card and click **✅ Approve**
5. The phone automatically receives a new credential and enters the chat page; from then on both devices share the same Owner's data

Key points:

- **Address auto-inference**: by default it uses the address you are currently visiting (the production domain on Cloud, the computer IP on LAN);
  when opened locally via `localhost` it automatically switches to the computer's LAN IP. **No need to configure `APP_BASE_URL`**;
  use it only to override when the inference is not what you expect.
- The QR code contains **only** a one-time ticket (`bt_` prefix), no Owner Key and no Device Token
- Tickets expire in 5 minutes and can be used only once; the desktop can "Reject / Cancel / Revert approval" at any time
- Claiming the Token on the phone also needs a claim secret that exists only in this browser session; if lost on refresh it **fails closed** and you must scan again
- A new device gets an **independent** Device Token; revoking it in "Bound devices" invalidates it immediately
  and also invalidates any unfinished QR code it initiated
- Without `qrcode` installed no image is generated and the page shows a copyable link instead; functionality is unaffected

---

## 8. Deploying to Streamlit Community Cloud

1. Push the code to GitHub (make sure `secrets.toml` is not committed)
2. Open <https://share.streamlit.io> → **Create app**
3. Select the repo / branch / entry `app.py`
4. **Advanced settings**:
   - **Choose Python version 3.12** (3.14 cannot install crewai and the build fails directly)
   - Paste the Secrets from section 6
5. Deploy and watch the build log: it should show `Successfully installed crewai-...`
6. After deployment, bind the first device with the Owner Key; enter the same Owner Key on the phone to share data

**After changing dependencies**: edit `requirements.txt` and push; Cloud reinstalls automatically; if it does not trigger, use **Manage app → Reboot**. For a full rebuild, Delete + Create again.

---

## 9. Tests

```bash
python -m tests.test_storage          # Phase 1: storage
python -m tests.test_database         # Phase 1: database
python -m tests.test_owner            # Phase 2: Owner Key
python -m tests.test_device_binding   # Phase 2: multi-device
python -m tests.test_device_revocation
python -m tests.test_data_isolation
python -m tests.test_outline_agent    # Phase 3: Agent (offline)
python -m tests.test_exam_agent
python -m tests.test_grading_agent
python -m tests.test_review_flow      # Phase 3: Flow (real DB)
python -m tests.test_flow_recovery
python -m tests.test_exam_snapshot    # Phase 5: question snapshot after submission (real DB)
python -m tests.test_storage_quota    # Phase 4: single-bucket 1 GB capacity (real DB, needs 0004)
python -m tests.test_storage_quota_unit  # Phase 4: capacity pure logic (offline)
python -m tests.test_qr_binding       # Phase 5: QR binding (real DB, needs 0005)
python -m tests.test_qr_token_offline # Phase 5: ticket/link pure logic (offline)
python -m tests.test_ui_services      # Phase 4: service layer
python -m tests.test_app_smoke        # Phase 4: AppTest smoke test
```

- All tests use **only a test Owner** (random UUID) and clean up the data they create
- Agent tests use a **fake LLM runner** with zero API calls; to verify a real model: `RUN_LIVE_LLM=1 python -m tests.test_outline_agent`
- Clean up Phase 1 leftovers: `python -m tests.cleanup_test_data`

---

## 10. Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| `No module named 'supabase'` / `'crewai'` | Dependencies not installed | `pip install -r requirements.txt` |
| Cloud build reports `No matching distribution found for crewai` | Python 3.14 | Change Advanced settings to 3.12, delete and recreate the app |
| `column ... does not exist` | Migrations not run | Run 0002, 0003 in order |
| Upload says "please run 0004_storage_quota.sql first" | Capacity functions/tables missing | Run `database/migrations/0004_storage_quota.sql` |
| Scan says "please run 0005_device_qr_binding.sql first" | Ticket table/functions missing | Run `database/migrations/0005_device_qr_binding.sql` |
| Phone opens a blank page after scanning | Phone and computer are not on the same network | Use the same Wi-Fi locally; Cloud deployments do not have this issue |
| Says "the auto-detected address is localhost" | Local access and no LAN IP detected | Open the site via `http://<computer LAN IP>:8501` before generating the QR code |
| Phone keeps saying "waiting for desktop approval" | Approval not clicked on the desktop | Click "Approve" in Device Management; regenerate the QR code if expired |
| Phone says "request credential was lost" | Refresh/browser switch lost the claim secret | Cancel the binding on the desktop and scan again |
| QR code image cannot be generated | `qrcode` not installed | `pip install "qrcode[pil]"`; binding by link also works without it |
| Upload says "not enough project storage space" | Used space near 1 GB | Delete unneeded courseware in the sidebar's "📂 Manage Database File" |
| Storage display disagrees with reality | 60-second cache | Refresh the page, or lower `STORAGE_USAGE_CACHE_SECONDS` |
| Table/bucket does not exist | `schema.sql` not run | Run `database/schema.sql` |
| Upload succeeds but the ▶️ Start button is disabled | LLM not configured | Set `OPENAI_API_KEY` / `OPENAI_MODEL` in Secrets; the saved courseware stays pending and can be started afterwards |
| Clicking ▶️ Start fails (outline / quiz) | Bad key, network, or proxy does not support the model | Check `OPENAI_*` and the logs; the stage stays on the Start button — fix and click again, nothing needs to be re-uploaded |
| Page stuck on "Processing, please wait…" in an unfinished review | Legacy record stopped mid-stage | Not shown any more: every unfinished stage shows the action button that continues the flow (Start / Start quiz / Finish grading / Finish results) |
| Logged out after refresh / always have to click "Use link mode" | Chrome blocked third-party Cookies (Streamlit Cloud pages run in a cross-site iframe) | **Handled automatically**: a successful bind writes both the Cookie and the address-bar credential; when the Cookie is unavailable it falls back to link mode. If the URL credential is lost, re-enter the Owner Key to bind; you can also set `AUTH_PERSISTENCE_MODE="both"` |
| "Device has been revoked" | Revoked on another device | Re-bind with the Owner Key |
| Grading shows 0 and asks for manual review | The model output invalid JSON | Retry; or lower the temperature |
| `PermissionError: ...\CrewAI` | Read-only HOME | Set `CREWAI_DATA_DIR=./.crewai-data` |
| Console floods `gbk codec` | Windows terminal encoding | Already handled automatically in `prepare_environment()` |
| Phone cannot open the app | Not on the same network / firewall | Use the LAN IP; or deploy to Cloud and use the domain |

---

## 11. Security notes

- **RLS does not restrict service_role**: data isolation relies on server-side `owner_id` filtering + the ownership checks in `auth/guards.py`
- **owner_id comes only from device Token resolution**; a front-end-supplied value is rejected by `reject_foreign_owner()`
- **Device Tokens are stored only as sha256**; a database CHECK enforces 64 hex characters
- **Public exam whitelist export**: `ExamPublicData.to_public_dict()` is the only outward path; reviewing questions after submission also goes through it, and the UI never receives the internal exam object
- Cookies cannot be HttpOnly (a Streamlit limitation), so Tokens are revocable at any time and have a `dt_` prefix for easy leak triage
- For first-time initialization, setting `AUTH_BOOTSTRAP_KEY` is recommended to avoid "the first visitor becomes the Owner"
- **Capacity statistics and accounting are server-side only**: functions such as `storage_usage_total()` are granted only to `service_role`;
  `storage_reservations` has RLS enabled with all privileges revoked from `anon`/`authenticated`
- **Reservations have a TTL**: a crashed upload never holds quota forever; all delete/commit operations carry the reservation id and are idempotent
- **Scan tickets**: `device_bind_tickets` stores only the sha256 of `bt_` tickets and `bc_` claims;
  the QR code contains no Owner Key / Device Token; 5-minute expiry, single use;
  **must be approved by an authenticated desktop**, and claiming the Token requires the phone session's claim secret (prevents screenshot forwarding)
- **New devices get independent Tokens**: never reusing the initiating device's Token; revocation takes effect immediately and invalidates the tickets it initiated

---

## 12. Known limitations

- Long courseware (>24,000 characters) is truncated when outlining; chunk retrieval (pgvector) is not implemented
- A session can hold multiple exams (retakes create new records); the main UI shows the **latest**, and others are viewable read-only via the "Quiz history" dropdown
- **The 1 GB project capacity is an application-level limit**; Supabase official quotas may differ — refer to the Dashboard Usage
- Used space is cached for 60 seconds (`STORAGE_USAGE_CACHE_SECONDS`), invalidated on upload/delete
- The recursive listing fallback uses 100 entries per page per level, up to 200 pages; normal capacity never hits the cap
- Streamlit Cloud free instances have memory/CPU limits; very long courseware and multiple Agent calls may trigger throttling
- Q&A is "stuff the full text into context", not RAG
