"""Review flow orchestration service (LLM-independent).

Responsibility boundaries:
  * Handles stage advancement, state persistence, permission checks, and resource ownership checks.
  * **Does not** own prompts or model calls — those live in agents/ and are injected via constructor
    parameters, so tests can inject fake Agents with zero API calls and full determinism.
  * Agents never touch the database directly: this service is the only data access entry point.

Persistence strategy (so progress "cannot rely only on memory / session_state"):
  * Each advance writes the complete ReviewFlowState into review_records.flow_state.
  * Recovery prefers flow_state (lossless); if absent, rebuilds from individual columns (legacy records).
"""

from __future__ import annotations

import logging
from typing import Any

from auth.guards import require_file, require_review, require_session
from auth.models import OwnerContext, PermissionDeniedError
from database import file_repository, review_repository
from database.supabase_client import ValidationError
from models.exam_models import ExamInternalData, ExamPublicData, ExamSettings
from models.flow_state import ReviewFlowState, ReviewStage
from models.grading_models import GradingReport
from models.outline_models import CourseOutline
from services.recommendations import build_recommendations
from services.text_extraction import extract_text

logger = logging.getLogger(__name__)


class StageError(RuntimeError):
    """The current stage does not allow this operation."""


class ReviewService:
    """The single orchestration entry point for the review flow."""

    def __init__(
        self,
        *,
        outline_teacher: Any | None = None,
        examiner: Any | None = None,
        grader: Any | None = None,
        storage: Any | None = None,
    ) -> None:
        self._outline_teacher = outline_teacher
        self._examiner = examiner
        self._grader = grader
        self._storage = storage

    # ------------------------------------------------------------------
    # Lazy Agent construction (import crewai / read keys only when actually called)
    # ------------------------------------------------------------------
    @property
    def outline_teacher(self) -> Any:
        if self._outline_teacher is None:
            from agents.outline_teacher import OutlineTeacher

            self._outline_teacher = OutlineTeacher()
        return self._outline_teacher

    @property
    def examiner(self) -> Any:
        if self._examiner is None:
            from agents.examiner import Examiner

            self._examiner = Examiner()
        return self._examiner

    @property
    def grader(self) -> Any:
        if self._grader is None:
            from agents.grading_teacher import GradingTeacher

            self._grader = GradingTeacher()
        return self._grader

    @property
    def storage(self) -> Any:
        if self._storage is None:
            from storage.file_storage import get_storage

            self._storage = get_storage()
        return self._storage

    # ==================================================================
    # Stage 0: create a review
    # ==================================================================
    def start(
        self,
        ctx: OwnerContext,
        session_id: str,
        *,
        exam_settings: ExamSettings | None = None,
    ) -> ReviewFlowState:
        """Start a review under a session (creates a new review record)."""
        session = require_session(session_id, ctx)
        settings = exam_settings or ExamSettings()

        record = review_repository.create_review(
            ctx.owner_id,
            session_id=session["id"],
            current_stage=ReviewStage.IDLE.value,
            status="draft",
            exam_settings=settings.model_dump(mode="json"),
            user_answers={},
        )

        state = ReviewFlowState(
            owner_id=ctx.owner_id,
            session_id=session["id"],
            review_id=record["id"],
            exam_settings=settings,
            current_stage=ReviewStage.IDLE,
        )
        self.save(ctx, state)
        logger.info("Review created: review_id=%s session=%s", record["id"], session["id"])
        return state

    # ==================================================================
    # "使用已上传课件": bind picked courseware(s) to this session and get ready to start
    # ==================================================================
    def start_with_files(
        self,
        ctx: OwnerContext,
        session_id: str,
        file_ids: list[str] | tuple[str, ...] | str,
        *,
        exam_settings: ExamSettings | None = None,
    ) -> ReviewFlowState:
        """Bind the picked uploaded courseware (already stored by the Owner) to a session review.

        Only binds state: no model call happens here, so the binding is saved even when the
        LLM is not configured yet; the caller can then start the flow later.

        * Every `file_id` is ownership-checked first (all-or-nothing, nothing written on failure);
        * An existing draft review of this session (outline/quiz not generated yet) is reused,
          so clicking twice or picking another file before starting never creates duplicate
          records;
        * Clicking again with the same pick on a bound draft is a no-op (returns it unchanged);
        * Only one primary `file_id` fits the review record; the first picked file becomes the
          primary reference and its text drives the outline, while the texts of the other picked
          files stay stored in `uploaded_files` (validated here so a wrong pick fails early).
        """
        require_session(session_id, ctx)
        ids = [str(fid).strip() for fid in ([file_ids] if isinstance(file_ids, str) else file_ids) if str(fid).strip()]
        if not ids:
            raise ValidationError("Please choose an uploaded courseware file first")
        # De-duplicate while keeping the user's order
        ids = list(dict.fromkeys(ids))

        # Ownership check of every file up front (raises PermissionDeniedError / ValidationError)
        rows = [require_file(fid, ctx) for fid in ids]

        # Re-entrancy: a double click / repeated click with the same pick on a review that already
        # bound this file and has not generated anything yet is a no-op (no new record, no rewrite).
        latest = self.find_latest_for_session(ctx, session_id)
        if (
            latest is not None
            and latest.course_outline is None
            and latest.public_exam is None
            and latest.file_id == ids[0]
            and len(ids) == 1
        ):
            logger.info(
                "Courseware already bound to the current draft; skipping: review=%s file=%s",
                latest.review_id,
                latest.file_id,
            )
            return latest

        if latest is not None and latest.course_outline is None and latest.public_exam is None:
            # Reuse the pending draft — whether it is empty or already bound to another pick
            # (the user changed their mind before starting). No duplicate review record.
            state = latest
        else:
            state = self.start(ctx, session_id, exam_settings=exam_settings)

        # All-or-nothing inside the loop: validate every file's text first, then attach.
        for row in rows:
            if (row.get("extracted_text") or "").strip():
                continue
            data = self.storage.download_file(row["storage_path"])
            if not extract_text(row.get("original_filename") or "", data).strip():
                raise ValidationError(
                    f"The courseware '{row.get('original_filename') or row['id']}' has no extractable text "
                    "(it may be a scanned PDF); please try another file"
                )

        # The first picked file becomes the primary reference (state.file_id) and its text is what
        # state.extracted_text holds; it is attached last so it wins over any other picked file.
        for row in reversed(rows):
            state = self.attach_file(ctx, state, row["id"])
        logger.info(
            "Courseware bound to review: session=%s review=%s files=%d primary=%s",
            session_id,
            state.review_id,
            len(rows),
            state.file_id,
        )
        return state

    # ==================================================================
    # Stage 1: read courseware
    # ==================================================================
    def attach_file(
        self,
        ctx: OwnerContext,
        state: ReviewFlowState,
        file_id: str,
    ) -> ReviewFlowState:
        """Attach the courseware to this review and extract its text (reusing an existing parse if possible)."""
        file_row = require_file(file_id, ctx)

        text = (file_row.get("extracted_text") or "").strip()
        if text:
            logger.info("Reusing already-extracted text: file_id=%s length=%d", file_id, len(text))
        else:
            data = self.storage.download_file(file_row["storage_path"])
            text = extract_text(file_row["original_filename"], data)
            if not text.strip():
                raise ValidationError(
                    "The courseware has no extractable text (it may be a scanned PDF); please try another file"
                )
            file_repository.save_extracted_text(ctx.owner_id, file_id, text)
            logger.info("Text extracted: file_id=%s length=%d", file_id, len(text))

        state.file_id = file_id
        state.source_filename = file_row.get("original_filename")
        state.extracted_text = text
        state.current_stage = ReviewStage.OUTLINE
        state.error = None
        return self.save(ctx, state)

    # ==================================================================
    # Stage 2: generate outline
    # ==================================================================
    def generate_outline(self, ctx: OwnerContext, state: ReviewFlowState) -> ReviewFlowState:
        self._require_stage(state, ReviewStage.OUTLINE)
        if not state.extracted_text.strip():
            raise StageError("There is no courseware text yet; call attach_file() first")
        if state.course_outline is not None and not state.course_outline.is_empty():
            # Already generated (e.g. a double click on Start): returning the existing outline
            # instead of calling the model again keeps the step idempotent.
            logger.info("Outline already exists; skipping regeneration: review=%s", state.review_id)
            return state

        outline: CourseOutline = self.outline_teacher.generate(
            state.extracted_text,
            course_hint=state.source_filename,
        )
        state.course_outline = outline
        state.current_stage = ReviewStage.AWAITING_OUTLINE_CONFIRM
        state.outline_confirmed = False
        state.error = None
        return self.save(ctx, state)

    def confirm_outline(
        self,
        ctx: OwnerContext,
        state: ReviewFlowState,
        *,
        confirmed: bool = True,
    ) -> ReviewFlowState:
        """Wait for the user to confirm the outline. Once confirmed, move to exam generation."""
        self._require_stage(state, ReviewStage.AWAITING_OUTLINE_CONFIRM)
        state.outline_confirmed = bool(confirmed)
        if confirmed:
            state.current_stage = ReviewStage.EXAM
        return self.save(ctx, state)

    # ==================================================================
    # Stage 3: generate exam
    # ==================================================================
    def generate_exam(
        self,
        ctx: OwnerContext,
        state: ReviewFlowState,
        *,
        settings: ExamSettings | None = None,
    ) -> ReviewFlowState:
        if state.current_stage not in (ReviewStage.EXAM, ReviewStage.AWAITING_OUTLINE_CONFIRM):
            raise StageError(
                f"Cannot generate an exam in the current stage {state.current_stage.value}; "
                "confirm the outline first (confirm_outline)"
            )
        if state.course_outline is None:
            raise StageError("There is no outline yet; cannot generate an exam")
        # Once generated, an exam is immutable: a new quiz must create a new review record via retake(),
        # otherwise it would overwrite the old paper, answers, and grading results (data loss).
        # If a state rebuilt from a database row already has an exam, this review has already generated one.
        previous_exam = False
        if state.review_id:
            try:
                row = require_review(state.review_id, ctx)
                previous_exam = bool(
                    (row.get("public_exam_data") or {}).get("questions")
                    or row.get("exam_questions")
                )
            except PermissionDeniedError:
                raise
            except Exception as exc:  # noqa: BLE001 - treat unreadable as a new record
                logger.debug("Failed to read existing exam before generation (ignored): %s", exc)
        if state.public_exam is not None or state.exam_questions or previous_exam:
            raise StageError(
                "This review already has an exam and cannot be regenerated in place; "
                "to practice again, use regenerate (it creates a new quiz record and keeps the old one)"
            )

        if settings is not None:
            state.exam_settings = settings

        result = self.examiner.generate(state.course_outline, state.exam_settings)
        public: ExamPublicData = result.public
        internal: ExamInternalData = result.internal
        internal.assert_consistent(public)

        state.public_exam = public
        state.internal_exam_data = internal
        state.exam_questions = list(public.questions)
        state.current_stage = ReviewStage.AWAITING_ANSWERS
        state.user_answers = {}
        state.grading_results = None
        state.error = None
        return self.save(ctx, state)

    # ==================================================================
    # Stage 4: submit answers
    # ==================================================================
    def submit_answers(
        self,
        ctx: OwnerContext,
        state: ReviewFlowState,
        answers: dict[str, str],
    ) -> ReviewFlowState:
        self._require_stage(state, ReviewStage.AWAITING_ANSWERS)
        if not state.has_exam:
            raise StageError("There is no exam yet; cannot submit answers")

        valid_ids = {q.question_id for q in state.exam_questions}
        unknown = set(answers) - valid_ids
        if unknown:
            raise ValidationError(f"Submitted non-existent questions: {sorted(unknown)}")

        cleaned = {str(k): str(v).strip() for k, v in answers.items()}
        state.user_answers.update(cleaned)
        state.current_stage = ReviewStage.GRADING
        state.error = None
        return self.save(ctx, state)

    # ==================================================================
    # Stage 5: grading
    # ==================================================================
    def grade(self, ctx: OwnerContext, state: ReviewFlowState) -> ReviewFlowState:
        self._require_stage(state, ReviewStage.GRADING)
        if state.public_exam is None or state.internal_exam_data is None:
            raise StageError("Missing exam data; cannot grade")

        report: GradingReport = self.grader.grade(
            state.public_exam,
            state.internal_exam_data,
            state.user_answers,
            outline=state.course_outline,
        )
        # Recompute to ensure the 100-point score comes from code, not the model
        report.recompute()

        state.grading_results = report
        state.recommendations = report.recommendations
        state.current_stage = ReviewStage.RECOMMENDATION
        state.error = None
        return self.save(ctx, state)

    # ==================================================================
    # Stage 6: study recommendations
    # ==================================================================
    def recommend(self, ctx: OwnerContext, state: ReviewFlowState) -> ReviewFlowState:
        self._require_stage(state, ReviewStage.RECOMMENDATION)
        report = state.grading_results
        if report is None:
            raise StageError("There are no grading results yet; cannot generate recommendations")

        if not state.recommendations:
            state.recommendations = build_recommendations(
                report.weak_points, state.course_outline
            )
        state.current_stage = ReviewStage.COMPLETED
        state.error = None
        return self.save(ctx, state)

    def retake(
        self,
        ctx: OwnerContext,
        state: ReviewFlowState,
        *,
        settings: ExamSettings | None = None,
    ) -> ReviewFlowState:
        """Regenerate an exam: **create a new review record**, keeping the old paper/answers/score intact.

        Same outline, same courseware, attempt_no incremented;
        the returned state points to the new review_id and becomes the session's "latest quiz".
        """
        return self._start_new_attempt(ctx, state, settings=settings, subset=None)

    def retake_weak(
        self,
        ctx: OwnerContext,
        state: ReviewFlowState,
        *,
        settings: ExamSettings | None = None,
    ) -> ReviewFlowState:
        """Regenerate an exam for weak knowledge points only (mistake retake), also creating a new review record."""
        report = state.grading_results
        if report is None or not report.weak_points:
            raise StageError("There are no weak knowledge points; cannot practice mistakes")
        if state.course_outline is None:
            raise StageError("Missing outline; cannot retake")

        weak_names = [w.knowledge_point for w in report.weak_points]
        subset = state.course_outline.subset(weak_names)
        if not subset.all_topics():
            raise StageError("The weak knowledge points cannot be found in the outline")

        return self._start_new_attempt(ctx, state, settings=settings, subset=subset)

    def _start_new_attempt(
        self,
        ctx: OwnerContext,
        state: ReviewFlowState,
        *,
        settings: ExamSettings | None,
        subset: CourseOutline | None,
    ) -> ReviewFlowState:
        """Generate an exam on a new review record.

        The old state is read-only (save is not called), so no field of the old review_records row is written.
        The new record is first persisted as draft, then generate_exam writes the full exam.
        """
        if state.review_id and state.owner_id == ctx.owner_id:
            # Persisted old review: confirm ownership before copying
            require_review(state.review_id, ctx)
        if not state.session_id:
            raise StageError("Missing session information; cannot regenerate an exam")

        base_outline = state.course_outline if subset is None else subset
        if base_outline is None or not base_outline.all_topics():
            raise StageError("There is no usable outline yet; cannot regenerate an exam")

        new_settings = settings or state.exam_settings
        next_attempt = max(1, int(state.attempt_no or 1)) + 1

        record = review_repository.create_review(
            ctx.owner_id,
            session_id=state.session_id,
            file_id=state.file_id,
            current_stage=ReviewStage.IDLE.value,
            status="draft",
            exam_settings=new_settings.model_dump(mode="json"),
            user_answers={},
        )

        fresh = ReviewFlowState(
            owner_id=ctx.owner_id,
            session_id=state.session_id,
            review_id=record["id"],
            file_id=state.file_id,
            extracted_text=state.extracted_text,
            source_filename=state.source_filename,
            course_outline=base_outline,
            exam_settings=new_settings,
            current_stage=ReviewStage.EXAM,
            attempt_no=next_attempt,
            outline_confirmed=True,
        )
        self.save(ctx, fresh)
        logger.info(
            "New quiz created: session=%s old review=%s → new review=%s attempt=%d",
            state.session_id,
            state.review_id,
            fresh.review_id,
            next_attempt,
        )
        return self.generate_exam(ctx, fresh, settings=new_settings)

    # ==================================================================
    # Persistence and recovery
    # ==================================================================
    def save(self, ctx: OwnerContext, state: ReviewFlowState) -> ReviewFlowState:
        """Write the whole state back to Supabase."""
        if not state.review_id:
            raise StageError("state is missing review_id; cannot save")
        if state.owner_id != ctx.owner_id:
            raise PermissionDeniedError("state.owner_id does not match the current device identity")

        payload = state.to_record_payload()
        review_repository.update_review_record(ctx.owner_id, state.review_id, **payload)
        return state

    def load(self, ctx: OwnerContext, review_id: str) -> ReviewFlowState:
        """Recover state from the database (prefer the flow_state snapshot)."""
        row = require_review(review_id, ctx)
        if row["owner_id"] != ctx.owner_id:
            raise PermissionDeniedError("The review record does not belong to the current Owner")

        snapshot = row.get("flow_state") or {}
        if snapshot:
            try:
                state = ReviewFlowState.model_validate(snapshot)
                if state.owner_id != ctx.owner_id:
                    raise PermissionDeniedError("Snapshot ownership mismatch; refusing to load")
                # The stage in the database is the latest source of truth
                if row.get("current_stage"):
                    state.current_stage = ReviewStage(row["current_stage"])
                state.review_id = row["id"]
                # The relational file_id column is authoritative for the bound courseware:
                # a snapshot written before the file was attached would otherwise look "unbound"
                # after a refresh and show the picker card again.
                if row.get("file_id") and not state.file_id:
                    state.file_id = str(row["file_id"])
                    if not state.extracted_text.strip():
                        state.extracted_text = row.get("extracted_text") or ""
                    if not state.source_filename:
                        try:
                            file_row = require_file(state.file_id, ctx)
                            state.source_filename = file_row.get("original_filename")
                        except Exception as exc:  # noqa: BLE001 - display name only
                            logger.debug("Could not resolve the bound courseware filename: %s", exc)
                return state
            except PermissionDeniedError:
                raise
            except Exception as exc:  # noqa: BLE001 - corrupt snapshot → fall back to column rebuild
                logger.warning("flow_state snapshot is corrupt; rebuilding from columns: %s", exc)

        return self._rebuild_from_row(ctx, row)

    def _rebuild_from_row(self, ctx: OwnerContext, row: dict[str, Any]) -> ReviewFlowState:
        """Legacy record support: rebuild from individual columns when there is no flow_state."""
        outline = None
        if row.get("course_outline"):
            outline = CourseOutline.model_validate(row["course_outline"])

        public_exam = None
        if row.get("public_exam_data"):
            public_exam = ExamPublicData.model_validate(row["public_exam_data"])

        internal = None
        if row.get("internal_exam_data"):
            internal = ExamInternalData.model_validate(row["internal_exam_data"])

        report = None
        if row.get("grading_results"):
            # Weak points and recommendations are kept in separate columns; reassemble them on restore,
            # otherwise old records would not show weak knowledge points on the results page.
            report = GradingReport(
                exam_id=(public_exam.exam_id if public_exam else ""),
                grades=row["grading_results"],
                weak_points=row.get("weak_knowledge_points") or [],
                recommendations=row.get("recommendations") or [],
            ).recompute()

        state = ReviewFlowState(
            owner_id=ctx.owner_id,
            session_id=row.get("session_id") or "",
            review_id=row["id"],
            file_id=str(row["file_id"]) if row.get("file_id") else None,
            extracted_text=row.get("extracted_text") or "",
            course_outline=outline,
            exam_settings=ExamSettings.model_validate(row.get("exam_settings") or {}),
            public_exam=public_exam,
            internal_exam_data=internal,
            exam_questions=[q for q in (public_exam.questions if public_exam else [])],
            user_answers=row.get("user_answers") or {},
            grading_results=report,
            recommendations=report.recommendations if report else [],
            current_stage=ReviewStage(row.get("current_stage") or "idle"),
        )
        if state.file_id and not state.source_filename:
            try:
                state.source_filename = require_file(state.file_id, ctx).get("original_filename")
            except Exception as exc:  # noqa: BLE001 - display name only
                logger.debug("Could not resolve the bound courseware filename: %s", exc)
        return state

    def resume(self, ctx: OwnerContext, review_id: str) -> dict[str, Any]:
        """Resume an unfinished review and return a hint for the next action."""
        state = self.load(ctx, review_id)
        action = state.next_action()
        logger.info("Resuming review: review_id=%s stage=%s next_action=%s", review_id, state.current_stage.value, action)
        return {
            "state": state,
            "review_id": review_id,
            "current_stage": state.current_stage.value,
            "next_action": action,
            "question_count": len(state.exam_questions),
            "answered_count": len(state.user_answers),
        }

    def find_latest_for_session(
        self, ctx: OwnerContext, session_id: str
    ) -> ReviewFlowState | None:
        """Get the latest review for this session (used to auto-resume after a refresh)."""
        require_session(session_id, ctx)
        row = review_repository.get_review_record(ctx.owner_id, session_id=session_id)
        if row is None:
            return None
        return self.load(ctx, row["id"])

    # ------------------------------------------------------------------
    # Quiz history (read-only): retakes create new records, so old papers must be reopenable
    # ------------------------------------------------------------------
    def list_attempts(self, ctx: OwnerContext, session_id: str) -> list[dict[str, Any]]:
        """List quiz summaries for a session, newest first."""
        require_session(session_id, ctx)
        rows = review_repository.list_review_records(
            ctx.owner_id, session_id=session_id, limit=50
        )
        return [review_repository.attempt_summary(row) for row in rows if _has_exam(row)]

    def summarize(self, ctx: OwnerContext, review_id: str) -> dict[str, Any]:
        """Summary of a single historical quiz (read-only, does not advance the flow)."""
        row = require_review(review_id, ctx)
        return review_repository.attempt_summary(row)

    def load_attempt(self, ctx: OwnerContext, review_id: str) -> ReviewFlowState:
        """Recover a historical quiz read-only by id (to view the original questions and grading results)."""
        return self.load(ctx, review_id)

    # ------------------------------------------------------------------
    @staticmethod
    def _require_stage(state: ReviewFlowState, expected: ReviewStage) -> None:
        if state.current_stage is not expected:
            raise StageError(
                f"The current stage is {state.current_stage.value}; "
                f"this operation is only allowed in the {expected.value} stage"
            )


def to_public_exam(state: ReviewFlowState) -> dict[str, Any]:
    """Export the safe part of the exam to the front end (whitelist, never contains answers)."""
    if state.public_exam is None:
        return {"exam_id": None, "questions": []}
    return state.public_exam.to_public_dict()


def public_exam_snapshot(row: dict[str, Any]) -> dict[str, Any]:
    """Reconstruct the public exam snapshot from a database row (through the ExamPublicData whitelist only).

    Prefers the public_exam_data column; legacy records without it fall back to the exam_questions column.
    Both contain only public fields, so no standard answer can leak here.
    """
    data = row.get("public_exam_data") or {}
    if data.get("questions"):
        return ExamPublicData.model_validate(data).to_public_dict()

    questions = row.get("exam_questions") or []
    if questions:
        exam = ExamPublicData(
            exam_id=(data.get("exam_id") or ""),
            title=(data.get("title") or "Review Quiz"),
            total_marks=float(data.get("total_marks") or 0.0),
            questions=questions,
        )
        exam.recompute_total()
        return exam.to_public_dict()

    return {"exam_id": data.get("exam_id"), "title": data.get("title"), "questions": []}


def graded_answers(row: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Convert per-question grading results from the database into {question_id: public fields}.

    Picks only the fields the UI needs; the GradingReport instance itself never leaves the server.
    """
    result: dict[str, dict[str, Any]] = {}
    for grade in row.get("grading_results") or []:
        question_id = grade.get("question_id")
        if not question_id:
            continue
        result[str(question_id)] = {
            "user_answer": grade.get("user_answer") or "",
            "standard_answer": grade.get("standard_answer") or "",
            "full_marks": grade.get("full_marks"),
            "awarded_marks": grade.get("awarded_marks"),
            "grading_status": grade.get("grading_status"),
            "explanation": grade.get("explanation") or "",
            "knowledge_point": grade.get("knowledge_point"),
            "score_basis": grade.get("score_basis"),
        }
    return result


def to_public_report(state: ReviewFlowState) -> dict[str, Any] | None:
    """Read-only view of the score report (public exam snapshot + per-question results + weak points + recommendations).

    Returns None when there is no exam.
    """
    if state.public_exam is None:
        return None
    report = state.grading_results
    weak_points = []
    recommendations = []
    percent_score = None
    awarded_total = None
    raw_total = None
    counts: dict[str, int] = {"correct": 0, "partial": 0, "incorrect": 0, "unanswered": 0}

    if report is not None:
        percent_score = report.percent_score
        awarded_total = report.awarded_total
        raw_total = report.raw_total
        weak_points = [w.model_dump(mode="json") for w in report.weak_points]
        recommendations = [r.model_dump(mode="json") for r in report.recommendations]
        grades = graded_answers(
            {"grading_results": [g.model_dump(mode="json") for g in report.grades]}
        )
        for grade in report.grades:
            key = grade.grading_status.value
            counts[key] = counts.get(key, 0) + 1
    else:
        grades = {}

    return {
        "exam": state.public_exam.to_public_dict(),
        "grades": grades,
        "percent_score": percent_score,
        "awarded_total": awarded_total,
        "raw_total": raw_total,
        "weak_points": weak_points,
        "recommendations": recommendations,
        "counts": counts,
        "attempt_no": state.attempt_no,
    }


def _has_exam(row: dict[str, Any]) -> bool:
    """Whether this review record has ever generated an exam (used to filter history lists)."""
    return bool(
        ((row.get("public_exam_data") or {}).get("questions"))
        or (row.get("exam_questions") or [])
    )


__all__ = [
    "ReviewService",
    "StageError",
    "graded_answers",
    "public_exam_snapshot",
    "to_public_exam",
    "to_public_report",
]
