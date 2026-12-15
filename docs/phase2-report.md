# Phase Handoff Report · Phase 2 (Single-bucket project capacity management)

- Phase: Phase 2 — single bucket `study-materials`, 1 GB project capacity / 50 MB per file
- Status: **Completed and accepted against the real database (51/51)**
- Database migration: `database/migrations/0004_storage_quota.sql` — **already run by the user**
- Completed on: 2026-12-14

---

## 0. Acceptance result correction log (2026-12-14)

First run of `tests.test_storage_quota` was **47/48**; the single failure was:

```
- Quota is usable after an expired reservation is reclaimed: expected True, got False
```

### Root cause: the test case's own assertion was wrong, not a product defect

The case set "project total capacity" to `used + 1 byte` and then required a `2 MB` reservation to succeed.
That is mathematically impossible and has nothing to do with expiry reclamation.

Step-by-step reproduction (real database):

```
usage: used_bytes = 742106
reserve expired        -> succeeded (status=reserved)
force expire           -> expiry pushed to 2000-01-01
storage_reserved_total -> 0      <- the expired reservation was indeed reclaimed
target total_bytes     -> 742107 (used + 1)
reserve 2 MB @ total=742107 -> None <- physically impossible, unrelated to reclamation
expired row status     -> released <- reclamation logic ran correctly
```

**Conclusion: the expiry reclamation (`status='released'`) of `reserve_storage_slot()` works correctly.**

### Fix content (test only; product code unchanged)

Rewrote `[10] Expired reservations are reclaimed automatically`, set the budget to "used + 1 MB", and split it into 6 independent assertions:

1. Can reserve before expiry;
2. **While the reservation is valid** a second 1 MB request is rejected (proving the quota is really held);
3. A valid reservation is counted in `storage_reserved_total` (= 1 MB);
4. After forcing expiry `storage_reserved_total` returns to zero;
5. After expiry the same quota can be reserved again (the original failed item);
6. The expired record's status becomes `released` (the original assertion allowed `released` or `reserved`, too loose; now tightened).

### Result after the fix

```
python -m tests.test_storage_quota
Result: 51/51 passed, 0 failed
```

Cleanup check (after the test):

```
bucket usage: {'object_count': 1, 'total_bytes': 742106}   <- still the original courseware
active reservations: 0
reservation rows: 0
uploaded_files: [('SWE202 Topic 06-3 Interaction Diagrams.pdf', 742106)]
owners: 1   reviews: 1
```

---

## 1. Design points (per the two confirmed choices)

| Decision | Chosen |
|---|---|
| Metadata write order | **Plan B**: validate → pre-select path → atomic reserve → upload object → write `uploaded_files` → commit reservation |
| Used-space definition | **Plan A**: real Storage objects (`storage.objects`), not local records |

- Only one bucket `study-materials` (private; nothing migrated, no existing courseware deleted).
- **No new `bucket_id`, no multi-bucket tables, no bucket-selection logic** (the old 10-bucket plan is deprecated).
- 1 GB is an **application-level limit**, explicitly stated in the UI and README, not passed off as a Supabase official quota.

---

## 2. Modified and added files

| File | Type | Notes |
|---|---|---|
| `database/migrations/0004_storage_quota.sql` | **Added** | `storage_reservations` table; `storage_usage_total()` / `storage_usage_by_prefix()` / `storage_reserved_total()` / `reserve_storage_slot()` / `commit_storage_reservation()` / `release_storage_reservation()`; all `SECURITY DEFINER` + granted only to `service_role` |
| `database/storage_repository.py` | **Added** | The only place accessing the reservation table and RPCs; detects "migration not run" and gives an actionable error |
| `services/storage_quota_service.py` | **Added** | Capacity decision (pure functions), usage snapshot, reserve/commit/release, storage summary, byte formatting |
| `services/file_service.py` | Rewritten | Reservation-based upload + three failure compensations; delete changed to "confirm the object is deleted before deleting metadata"; added `count_courseware` / `download_courseware` / `storage_summary` / `check_upload_size` |
| `storage/file_storage.py` | Modified | Added `upload_to_path()`, `ensure_unique_path()`, `get_object_size()` (`bucket.info`), `list_objects_recursive()` (explicit recursion + pagination), `UsageCache`; cache invalidated automatically after `delete_file`; error messages no longer hard-code the bucket name |
| `config/settings.py` | Modified | `DEFAULT_MAX_UPLOAD_MB` 25 → **50**; added `STORAGE_TOTAL_MB` (1024), `STORAGE_RESERVATION_TTL_SECONDS` (900), `STORAGE_USAGE_CACHE_SECONDS` (60) |
| `.streamlit/secrets.toml` | Modified | `MAX_UPLOAD_MB = 50`; added `STORAGE_TOTAL_MB = 1024` (real keys unchanged) |
| `.streamlit/secrets.toml.example` | Modified | Synced the new config entries and notes |
| `ui/sidebar.py` | Modified | Added the "💾 Storage" panel (total/used/remaining/courseware count/per-file limit/progress bar); courseware items get a delete button + confirmation |
| `ui/chat.py` | Modified | Upload area shows pending file size and space check result; pre-check before upload; clear error when space is insufficient |
| `README.md` | Modified | Capacity notes, 0004 migration steps, self-check SQL, troubleshooting, security and limits |
| `tests/test_storage_quota_unit.py` | **Added** | Offline pure-logic tests (53 items) |
| `tests/test_storage_quota.py` | **Added** | Real Supabase acceptance (skips clearly with exit code 2 if the migration is not run) |
| `docs/phase2-report.md` | **Added** | This report |

**Not modified**: `agents/`, `flows/`, `tasks/`, `models/`, `auth/`, `database/schema.sql`, `0002`, `0003`, `database/file_repository.py` (no `bucket_id` needed), `services/review_service.py` (`attach_file()` keeps using `storage_path`).

---

## 3. SQL Migration: `0004_storage_quota.sql`

### 3.1 New table

```sql
public.storage_reservations (
    id uuid pk,
    owner_id text -> owners(owner_id) on delete cascade,
    storage_path text not null,
    file_size bigint check (> 0),
    status text check in ('reserved','committed','released'),
    file_id uuid -> uploaded_files(id) on delete set null,
    created_at, expires_at, closed_at
)
```

Used only to represent **"bytes held by uploads not yet committed"**; it does not take part in final used-space statistics.

### 3.2 New functions

| Function | Purpose | Privilege |
|---|---|---|
| `storage_usage_total(bucket)` | whole-bucket object count + total bytes | service_role only |
| `storage_usage_by_prefix(bucket, prefix)` | statistics by prefix (e.g. one Owner) | service_role only |
| `storage_reserved_total()` | global bytes of valid reservations | service_role only |
| `reserve_storage_slot(...)` | atomic "check + claim"; returns empty if insufficient | service_role only |
| `commit_storage_reservation(id, file_id)` | mark committed (idempotent) | service_role only |
| `release_storage_reservation(id)` | return quota (idempotent) | service_role only |

All are `SECURITY DEFINER` with `revoke ... from public, anon, authenticated`.

### 3.3 How to run

Supabase Dashboard → SQL Editor → paste the whole block → Run (idempotent, re-runnable). See README section 5 for self-checks after running.

---

## 4. Real results

### 4.1 Offline tests (run)

```
python -m tests.test_storage_quota_unit
Result: 53/53 passed, 0 failed
```

Coverage: formatting; `used+size == total` allowed / `+1` rejected / per-file 50 MB limit; recursive statistics (across pages >100 entries); single object size; usage cache TTL and invalidation; upload order and 3 kinds of compensation; delete protection; missing-migration detection and degradation.

### 4.2 Real database acceptance (passed)

```
python -m tests.test_storage_quota
Result: 51/51 passed, 0 failed
```

Coverage: statistics consistency, normal 20 MB upload accounting, 51 MB rejected, insufficient remaining space rejected, exact-fill boundary,
space decreases after deletion, metadata kept when Storage deletion fails, no overselling under concurrency (10 grabbers for 3 slots, exactly 3 succeed),
cross-Owner isolation, expired reservation reclamation.

### 4.3 Regression tests (real run after the migration)

| Command | Result |
|---|---|
| `test_storage_quota` | **51/51 passed** |
| `test_storage_quota_unit` | 53/53 passed |
| `test_ui_services` | **52/52 passed** (was 48/49 before the migration; restored and added quota cases) |
| `test_storage` | 36/36 passed |
| `test_exam_snapshot` | 93/93 passed |
| `test_review_flow` | 46/46 passed |
| `test_flow_recovery` | 33/33 passed |
| `test_data_isolation` | 30/30 passed |
| `test_device_binding` | 34/34 passed |
| `test_device_revocation` | 33/33 passed |
| `test_app_smoke` | 7/7 passed |
| `test_database` | 32/33 (pre-existing failure, unrelated to this change) |

**Existing data integrity check**: the original PDF is still there (742,106 bytes), `uploaded_files` has 1 row,
`owners` 1 row, `review_records` 1 row — none changed.

---

## 5. How to measure the real size of `study-materials`

1. **Primary path (production)**: `storage_usage_total('study-materials')`; SQL sums directly over `storage.objects`
   (`metadata->>'size'`, falling back to `contentLength` when missing), in a single query.
2. **Fallback (Python)**: `FileStorage.list_objects_recursive()` explicit recursion + 100-entry pagination per level;
   matches the SQL result in practice (1 object / 742,106 bytes).
3. **Single object**: `FileStorage.get_object_size(path)` (the `size` field of `bucket.info()`),
   returns `None` when it does not exist.
4. **Display**: `storage_quota_service.storage_summary()`, used space/object count cached for 60s,
   actively invalidated after upload/delete/reservation commit.

---

## 6. 1 GB and concurrency control

- Decision: `used + reserved + size > total` → reject (the `<=` boundary is allowed, tested).
- `reserve_storage_slot()` performs, under `pg_advisory_xact_lock`:
  "reclaim expired reservations → read real used → add uncommitted reservations → decide → insert reservation";
  the lock key is a fixed constant (global 1 GB must be serialized across Owners).
- Reservation TTL defaults to 900 seconds; after a process crash it is reclaimed automatically by the next reservation.
- Failure compensation: upload failure → release reservation; database write failure → delete object + release reservation; neither leaves records.
- Delete: delete the object first and re-check with `exists()`; delete metadata only on success; on failure keep the record and raise.

---

## 7. 50 MB per-file limit check

| Location | Before | After |
|---|---|---|
| Bucket `file_size_limit` | 52,428,800 | unchanged ✅ |
| `config.DEFAULT_MAX_UPLOAD_MB` | 25 | **50** ✅ |
| `secrets.toml` `MAX_UPLOAD_MB` | 25 | **50** ✅ |
| `.streamlit/config.toml` `maxUploadSize` | 50 | unchanged ✅ |
| `file_repository.MAX_FILE_SIZE_BYTES` | 50 MB | unchanged ✅ |

---

## 8. Verified: safe behavior when the migration is missing

When 0004 has not been run, upload is rejected at the first step:

```
QuotaSchemaMissingError: reserve storage capacity failed: reserve_storage_slot() does not exist.
Please run database/migrations/0004_storage_quota.sql in the Supabase SQL Editor first
```

There is no way to "bypass the capacity check and write straight to Storage". The sidebar storage panel shows
"⚠️ Storage statistics are unavailable (check whether the 0004 migration has been run)".

---

## 9. Open issues

1. **Browser-side hard limit**: Streamlit `maxUploadSize = 50` intercepts oversized files before the server,
   so the end-to-end "upload 51 MB is rejected" path is intercepted by Streamlit on Cloud;
   the server keeps the same validation (`tests/test_storage_quota.py` verifies it directly on the server).
2. **No automatic cleanup job for `storage_reservations`**: expired records stay in `released` status for troubleshooting;
   a `pg_cron` job can be added for periodic cleanup (out of scope for this phase).
3. `test_database` still has one **pre-existing** test-authoring failure
   (`update_session forbids changing owner_id`, duplicate Python argument), not fixed.
4. The storage panel's 60-second cache means that after **another device** uploads, this machine refreshes at most 60 seconds later;
   this machine's own upload/delete invalidates the cache immediately.

---

## 10. Acceptance commands (all passed)

```bash
python -m tests.test_storage_quota       # 51/51 passed
python -m tests.test_storage_quota_unit  # 53/53 passed
python -m tests.test_ui_services         # 52/52 passed
```
