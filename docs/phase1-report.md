# Phase Handoff Report · Phase 1 (Exam question persistence fix)

- Phase: Phase 1 — Original questions remain viewable after submitting answers
- Status: **Completed; awaiting confirmation before Phase 2**
- Database migration: **None (this phase needs no SQL Migration)**
- Completed on: 2026-12-14

---

## 1. Problem analysis (review conclusions)

The data layer never lost the questions: `generate_exam()` already wrote the exam to
`review_records.public_exam_data`, `exam_questions`, and `flow_state`.
The real problems were two:

1. **Wrong UI branch**: `RECOMMENDATION` / `COMPLETED` only call `render_report()`,
   which shows only "your answer / standard answer / grading explanation" and **does not show the question text or options**;
   the `GRADING` / `FAILED` stages show only a single notice, so the questions disappear entirely.
2. **retake overwrote the old exam**: `retake()` / `retake_weak()` regenerated the exam on the **same review record**,
   overwriting `public_exam_data`, `user_answers`, and `grading_results`.

---

## 2. Modified and added files

| File | Type | Purpose |
|---|---|---|
| `services/review_service.py` | Modified | ① `generate_exam()` adds overwrite protection (in-memory state + database row double check); ② `retake()` / `retake_weak()` now use `_start_new_attempt()`, **create a new `review_records` row**, `attempt_no+1`, and write none of the old record's fields; ③ added `list_attempts()` / `summarize()` / `load_attempt()`; ④ added module functions `public_exam_snapshot()`, `graded_answers()`, `to_public_report()`, all through the public whitelist only; ⑤ `_rebuild_from_row()` fallback path restores `weak_knowledge_points` and `recommendations` |
| `database/review_repository.py` | Modified | Added `attempt_summary()`: compresses a review into a list item (**contains no question content**), used by the quiz history dropdown |
| `models/flow_state.py` | Modified | `to_record_payload()` prefers `grading_results.recommendations`, consistent with the state after `recommend()` |
| `ui/components.py` | Modified | Added pure functions `build_question_review_rows()` (merges public questions + user answers + grading results) and `format_attempt_label()`; added read-only rendering `render_question_review()` and `render_report_view()`; HTML degrades to a plain-text block, `unsafe_allow_html` is not used |
| `ui/report_view.py` | Rewritten | Now a thin adapter: receives the `to_public_report()` dict, merges into per-question review rows, and hands them to `render_report_view()`; keeps compatibility with the old `GradingReport` input |
| `ui/chat.py` | Modified | ① Added the `GRADING` branch: shows full original questions + user answers (**no answers shown**); ② `COMPLETED/RECOMMENDATION` now render the question review; ③ the `FAILED` branch can expand to show the original questions and submitted answers; ④ added the "Quiz history" dropdown to review old papers read-only; ⑤ the view switches to the new quiz after a retake; ⑥ fixed chat command keyword priority ("practice mistakes" is no longer stolen by a plain retake) |
| `README.md` | Modified | Updated capability overview, directory notes, test commands, known limits, security notes |
| `tests/test_exam_snapshot.py` | **Added** | Phase 1 dedicated acceptance (offline + real Supabase) |
| `tests/test_ui_services.py` | Modified | retake assertions changed to "creates a new record"; added history list and second-generation rejection assertions |
| `tests/test_flow_recovery.py` | Modified | Added "retake creates a new record; the old exam and old score are unchanged" assertions |

**Not modified**: `agents/`, `flows/`, `tasks/`, all SQL files, `database/schema.sql` and existing Migrations.
(`git diff -- database/schema.sql database/migrations/` is empty.)

---

## 3. SQL Migration and database operations

**This phase requires no new or executed SQL Migration.**

Reasons:

- `public_exam_data`, `exam_questions`, `user_answers`, `grading_results`,
  `weak_knowledge_points`, `recommendations`, `flow_state` are already created by `0003_review_flow.sql`;
- `attempt_no` lives in the `flow_state` snapshot, so no new column;
- the quiz history list reuses existing `review_records` rows, so no new table.

**Database operations required: none.**

(Read-only check: the existing `completed` record in the current database has all fields and needs no backfill.)

---

## 4. Test files and real run results

### 4.1 Phase 1 dedicated (added)

```bash
python -m tests.test_exam_snapshot
```

**Result: 93/93 passed, 0 failed**

Coverage:

| Acceptance point | Result |
|---|---|
| Start quiz and generate exam (5 questions, multiple-choice options complete) | PASS |
| Pre-submission public snapshot contains no `standard_answer` / `grading_rubric` | PASS |
| Question snapshot **unchanged word-for-word** after submitting answers | PASS |
| During grading (grading stage) all original questions and user answers are still available, with no answers shown | PASS |
| After grading, all 5 questions are reviewable, each showing its marks | PASS |
| Per-question marks correspond one-to-one with question ids (10/0/10/10/6) | PASS |
| User answers match the grading results | PASS |
| After refresh (brand-new service instance) question text, options, answers, percent score unchanged | PASS |
| When `flow_state` is missing, the column-rebuild fallback path still recovers questions, weak points, recommendations | PASS |
| Reopening a past session locates the same quiz and the original questions remain | PASS |
| Quiz history summary does not leak question content | PASS |
| `retake()` returns a new `review_id`, `attempt_no=2` | PASS |
| Old record question snapshot, answers, grading results, stage, `updated_at` all unchanged | PASS |
| Quiz history becomes 2 rows, newest first; the old quiz can still be opened read-only by id | PASS |
| `retake_weak()` also creates a new record (`attempt_no=3`); the 2nd quiz is not overwritten | PASS |
| Another Owner cannot `load_attempt()` / `list_attempts()` | PASS |
| Test data cleaned up (owner deleted completely) | PASS |

### 4.2 Regression tests (real run)

| Command | Result |
|---|---|
| `python -m tests.test_review_flow` | 46/46 passed |
| `python -m tests.test_flow_recovery` | 33/33 passed |
| `python -m tests.test_ui_services` | 52/52 passed |
| `python -m tests.test_app_smoke` | 7/7 passed |
| `python -m tests.test_exam_agent` | 26/26 passed |
| `python -m tests.test_grading_agent` | 44/44 passed |
| `python -m tests.test_outline_agent` | 23/23 passed |
| `python -m tests.test_storage` | 36/36 passed |
| `python -m tests.test_data_isolation` | 30/30 passed |
| `python -m tests.test_device_binding` | 34/34 passed |
| `python -m tests.test_device_revocation` | 33/33 passed |
| `python -m tests.test_owner` | 16/17 passed, 1 skipped, 0 failed |
| `python -m tests.test_database` | **32/33 passed, 1 failed (pre-existing, see below)** |

### 4.3 UI rendering check (real database, zero LLM calls)

Constructed three states with a temporary test Owner — "submitted but not graded / completed / after retake" —
and called `ui.chat._render_stage()`:

```
grading render OK
completed render OK
with-history render OK, attempts = 2
cleaned owner: True
```

All three branches raised no exceptions; test Owner data was cleaned up.

### 4.4 Pre-existing failure unrelated to this phase

`tests.test_database` → `update_session forbids changing owner_id`:
`TypeError: update_session() got multiple values for argument 'owner_id'`.

- Re-running after `git stash` of all changes gave **the same failure**, confirming it is pre-existing;
- The cause is that the test is written as `chat.update_session(session_id, TEST_OWNER, **{"owner_id": ...})`,
  so Python raises `TypeError` for the duplicate argument before entering the function — a **test-authoring issue**, not a business defect;
- Out of scope for this phase, so not modified. The test can be fixed in a later phase if desired.

Environment note: on Windows you must set `CREWAI_DATA_DIR=./.crewai-data` (documented in README),
otherwise crewai tries to write `%LOCALAPPDATA%\crewai\credentials` and raises `PermissionError`.

---

## 5. Behavior changes and compatibility

1. **Interface change (backwards compatible)**: `retake()` / `retake_weak()` return semantics changed from
   "a new state for the same review_id" to "the state of the new review". Callers only need the return value;
   `ui/chat.py` is updated accordingly and calls `st.rerun()`.
2. **New constraint**: the same `review_id` cannot call `generate_exam()` twice; any historical flow
   attempting to regenerate on the same review gets a clear `StageError`.
3. **Old data compatibility**: historical records (including the current `completed` one) need no migration;
   `to_public_report()` and the column-rebuild fallback path both render normally.
4. **Public/internal separation unchanged**: the UI receives only the whitelist fields of `ExamPublicData.to_public_dict()` and
   `graded_answers()`; Streamlit never touches `ExamInternalData`.

---

## 6. Open issues / known limitations

1. **1 pre-existing failure in `tests.test_database`** (see 4.4), unrelated to this change, not fixed.
2. **The quiz history dropdown is hidden when "only 1 quiz exists and it is the current record"**, to save space;
   it appears only when there are more.
3. **No `conftest`/pytest**: the project keeps its custom `Harness` script tests; this phase keeps that style.
4. **The `ui/report_view.py` rewrite has no dedicated UI snapshot test**: this round covered it with real-render smoke tests;
   if pixel-level regression is needed later, consider Streamlit `AppTest` login-state injection.
5. **Local Python is 3.13.13**, not actually run on 3.12; all APIs used are basic syntax, low risk.

---

## 7. Suggested next step (awaiting confirmation)

Proceed in order to **Phase 2: single Bucket (`study-materials`) 1 GB project capacity management**:

- per-file limit 50 MB (the database is already correct; align the code default with the Streamlit upload limit);
- add `0004_storage_quota.sql`: `storage_reservations` table + storage usage RPCs + atomic reservation RPC;
- metadata write order uses **Plan B** (reserve → upload → write metadata; delete object on failure);
- "used space" follows **real Storage object statistics** (Plan A).

**Please confirm the Phase 1 acceptance results, then I will start Phase 2 implementation.**
