# Phase Handoff Report · Phase 3 (QR-code device binding)

- Phase: Phase 3 — QR-code binding of a new device
- Status: **Completed and accepted against the real database (71/71)**
- Database migration: `database/migrations/0005_device_qr_binding.sql` — **already run by the user**
- Completed on: 2026-12-14

---

## 0. Acceptance addendum (2026-12-14)

### 0.1 Application address switched to auto-inference (no longer requires `APP_BASE_URL`)

User feedback: without `APP_BASE_URL` configured, the page reports "the current address cannot be opened by a phone" and cannot generate a QR code.

Cause: the old implementation read only `APP_BASE_URL` and never used `st.context.url` (the address in the browser bar).

Fix (changed `services/device_binding_service.py`, `services/qr_service.py`, `ui/device_management.py`):

Added `resolve_base_url()` with this priority:

1. Explicitly passed by the caller (tests)
2. `APP_BASE_URL` in Secrets (kept as an **optional** override)
3. `st.context.url` — Cloud automatically gets the production domain, LAN automatically gets the computer IP
4. If step 3 is `localhost` / `127.0.0.1`, automatically replace it with the LAN IP detected by the server (`detect_lan_ip()`)

Verification results (simulated browser addresses):

| Browser address | Resolved result | Source |
|---|---|---|
| `https://my-app.streamlit.app/` | `https://my-app.streamlit.app` | `detected` |
| `http://192.168.1.5:8501/` | `http://192.168.1.5:8501` | `detected` |
| `http://localhost:8501/` | `http://10.72.115.171:8501` | `detected-lan` |
| Address unavailable | relative path + clear notice | `none` |

`TicketHandle` got a new `url_source` field; the desktop shows a matching notice per source.
Offline tests grew from 39 items to **56 items** (added address inference/fallback/slash-handling cases).

### 0.2 Real-DB acceptance found and fixed one defect

First run of `tests.test_qr_binding`: **69/71**, 2 failures:

```
- Expired ticket cannot be requested: expected BindingError, but returned normally
- State advances to expired after expiry: expected 'expired', got 'requested'
```

**Root cause (product defect, not a test issue)**: `submit_request()` relied only on the database conditional update
`WHERE state='pending'`, and that condition **does not check `expires_at`**, so an expired ticket
could still be submitted by the phone. `inspect_ticket()` and the RPC claim both check expiry; only this spot was missing it.

**Fix**: before the state transition, `submit_request()` reads the ticket and validates
"exists → `state == pending` → not expired"; on expiry it also calls `expire_stale()` to persist it,
then raises `BindingError("The QR code has expired. Please generate a new one on the desktop.")`.

**After the fix**:

```
python -m tests.test_qr_binding
Result: 71/71 passed, 0 failed
```

---

## 1. Flow design

The desktop (authenticated device) and phone (unbound) are two independent Streamlit sessions;
**all shared state lives in Supabase's `device_bind_tickets` table**, and both ends poll it:

```
Desktop                                Phone
1. request_ticket() -> QR code/link
                                       2. Scan -> inspect_ticket() (read-only display)
                                       3. submit_request() -> pending->requested
                                          phone also gets claim_secret (session only)
4. Poll status(): see the request card
5. approve() -> requested->approved
                                       6. Poll request_status(): see approved
                                       7. claim() -> new independent Device -> consumed
8. Poll status() -> consumed (binding succeeded)
```

Polling uses `st.fragment(run_every=2)` (supported by Streamlit 1.68; older versions fall back to a manual refresh button).

---

## 2. Modified and added files

| File | Type | Notes |
|---|---|---|
| `database/migrations/0005_device_qr_binding.sql` | **Added** | `device_bind_tickets` table; `claim_device_bind_ticket()` atomic claim function; RLS + granted only to `service_role` |
| `database/device_binding_repository.py` | **Added** | Ticket CRUD and state machine; every state transition is a **conditional update with a precondition state**; detects "migration not run" |
| `services/device_binding_service.py` | **Added** | Initiate/inspect/request/approve/reject/cancel/claim/expire; URL construction; reachability check; time formatting |
| `services/qr_service.py` | **Added** | Server-side QR PNG generation; **falls back to a text link** when `qrcode` is not installed |
| `ui/device_qr_binding.py` | **Added** | Phone-side QR binding page (confirm -> wait for approval -> auto-claim and enter chat) |
| `ui/device_management.py` | Modified | Added "📱 Bind a new device by QR code": QR code, remaining time, request card, approve/reject/cancel, success notice |
| `ui/device_binding.py` | Modified | Entry intercepts `?bind_ticket=` and renders the scan page first; clears the URL parameter after completion |
| `auth/tokens.py` | Modified | Added generation and format checks for `bt_` tickets and `bc_` claim secrets |
| `auth/device_auth.py` | Modified | `revoke_device` / `unbind_current_device` **invalidate unfinished tickets initiated by that device** |
| `config/settings.py` | Modified | Added `APP_BASE_URL`, `BIND_TICKET_TTL_SECONDS` (300), `BIND_TICKET_ACTIVE_LIMIT` (3) |
| `.streamlit/secrets.toml.example` | Modified | Added Phase 5 configuration notes |
| `requirements.txt` | Modified | Added `qrcode[pil]` (optional dependency; degrades automatically if missing) |
| `README.md` | Modified | QR binding steps, security notes, migration 0005, troubleshooting, test commands |
| `tests/test_qr_token_offline.py` | **Added** | Offline pure-logic tests (39 items) |
| `tests/test_qr_binding.py` | **Added** | Real Supabase acceptance (exit code 2 if the migration is not run) |
| `docs/phase3-report.md` | **Added** | This report |

**Not modified**: `agents/`, `flows/`, `tasks/`, `models/`, the existing `schema.sql`/`0002`/`0003`/`0004`,
`services/review_service.py`, `services/file_service.py`, the Owner Key mechanism.

---

## 3. SQL Migration: `0005_device_qr_binding.sql`

### 3.1 New table `device_bind_tickets`

| Column | Notes |
|---|---|
| `id` | Primary key |
| `owner_id` | Owning Owner (-> `owners`) |
| `initiator_device_id` | Desktop device that initiated binding (-> `devices`, cascades on device deletion) |
| `ticket_hash` | Ticket sha256 (unique) |
| `claim_hash` | sha256 of the phone claim secret |
| `state` | `pending / requested / approved / consumed / cancelled / expired` |
| `requested_device_name` / `requested_user_agent` | Reported by the phone at request time |
| `requested_at / approved_at / created_at / expires_at / closed_at` | Timeline |
| `result_device_id` | The new device finally issued (-> `devices`) |

### 3.2 New function

`claim_device_bind_ticket(ticket_hash, claim_hash, device_token_hash)`

In **one transaction**: `SELECT ... FOR UPDATE` locks the ticket -> validate `state='approved'`, not expired,
claim matches -> conditional update to `consumed` -> insert the new `devices` row. An empty result means failure.
So **one ticket produces at most 1 device**; repeated calls never issue more.

### 3.3 How to run

Supabase Dashboard → SQL Editor → paste the whole block → Run (idempotent).

---

## 4. Security checklist

| Requirement | Implementation |
|---|---|
| QR code contains no permanent Owner Key | The link has only `?bind_ticket=bt_...`; tests assert no `ok_` |
| QR code contains no issued Device Token | Tests assert no `dt_`, and no `owner_id` |
| Ticket is short-lived | 300 seconds by default, configurable 60–1800 |
| Ticket is single-use | State machine + after `consumed`, `inspect/claim` all fail |
| One QR code cannot bind multiple devices | `claim_device_bind_ticket()` row lock + conditional update |
| Server-side validation | All checks are in the Service/Repository layer; the front end passes only the ticket literal |
| A QR code alone cannot add devices indefinitely | **Desktop approval is required**; an unapproved claim always fails |
| Screenshot / forwarding risk | Single-use + short TTL + explicit desktop approval + claim secret bound to the requesting session |
| New device gets an independent Token | `claim` generates a new `dt_`, unrelated to the desktop Token (tested) |
| Revocable | Reuses the existing revocation mechanism; takes effect immediately (tested) |
| Failure/cancel/timeout invalidates the credential | All three terminal states make subsequent `inspect/submit/claim` fail |

Other:

- The phone page shows only `Owner xxxxxxxx…` and the initiating device name; it **never returns** the full owner_id, hashes, or Keys.
- Tickets and claims are stored in the database **as sha256 only**.
- After a successful bind, the `bind_ticket` parameter is cleared from the address bar to avoid leaking into history/Referer.
- All operations on the binding page and device management page are based on `OwnerContext`; cross-Owner operations raise `PermissionDeniedError`.

---

## 5. Real results

### 5.1 Offline tests (run)

```
python -m tests.test_qr_token_offline
Result: 56/56 passed, 0 failed
```

Coverage: ticket/claim format and entropy, link contains no sensitive data, **application address auto-inference (including localhost -> LAN IP)**,
localhost unreachable check, parameter parsing tolerance, remaining time and mm:ss, QR fallback.

### 5.2 Real database acceptance (passed)

```
python -m tests.test_qr_binding
Result: 71/71 passed, 0 failed
```

Coverage: ticket hash storage, link contains no Owner Key/Device Token,
cannot claim without approval, wrong claim rejected, independent Token claimed after approval,
same ticket cannot bind twice, revocation works, revocation invalidates tickets, expired/cancelled/rejected all unusable,
cross-Owner rejection, refresh causes no wrong binding.

### 5.3 Regression tests (real run)

| Command | Result |
|---|---|
| `test_qr_token_offline` | 56/56 passed |
| `test_device_binding` | 34/34 passed |
| `test_device_revocation` | 33/33 passed |
| `test_data_isolation` | 30/30 passed |
| `test_app_smoke` | 7/7 passed |
| `test_storage_quota` | 51/51 passed |
| `test_exam_snapshot` | 93/93 passed |
| `test_review_flow` | 46/46 passed |
| `test_flow_recovery` | 33/33 passed |
| `test_ui_services` | 52/52 passed |

---

## 6. Open issues

1. **`qrcode` could not be installed on this machine**: the sandbox forbids pip from writing outside the temp directory (`Permission denied`).
   The code already degrades (the page shows a copyable link directly), so **functionality is unaffected**;
   on Streamlit Cloud `requirements.txt` installs it normally and QR images appear automatically.
   To generate images locally: run `pip install "qrcode[pil]"` in a normal terminal.
2. **Polling depends on `st.fragment(run_every=...)`**: Streamlit < 1.37 has no auto-refresh;
   the user needs to refresh the page manually (functionality is still complete, just less smooth).
3. **No browser end-to-end automation for real two-device scanning**; this round is covered by service-layer tests + render verification.
4. **The pre-existing failure in `test_database`** (`update_session duplicate argument`) is still not fixed, unrelated to this change.

---

## 7. Acceptance commands (all passed)

```bash
python -m tests.test_qr_binding        # 71/71 passed (real DB)
python -m tests.test_qr_token_offline  # 56/56 passed (offline)
```
