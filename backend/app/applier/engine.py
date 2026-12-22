"""Application Orchestration Engine & State Machine (§7, §8, §12).

Manages state machine:
  QUEUED -> STARTING -> AUTOFILLING -> PAUSED_FOR_REVIEW -> SUBMITTED
  or FAILED, BLOCKED, CAPTCHA_BLOCKED, DISCARDED.
Enforces:
  Daily application caps (LinkedIn <= 25, ATS <= 40).
  14-day company cooldown.
  Working window (08:30-18:30 local).
"""

from __future__ import annotations

import asyncio
import logging
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.applier.adapters import get_adapter_for_url
from app.applier.adapters.base import ApplicationSubmissionResult
from app.applier.runtime import get_browser_manager
from app.db import SessionLocal
from app.errors import AppException
from app.models.application import Application, QAAnswerAudit
from app.models.candidate import CandidateProfile
from app.models.job import Job
from app.schemas.profile import CandidateProfileOut
from app.system_settings import read_system_settings
from app.ws.telemetry import telemetry_hub

logger = logging.getLogger(__name__)

# In-memory registry of approval events for paused applications
_APPROVAL_EVENTS: dict[str, asyncio.Event] = {}
# In-memory cancellation signals and active tasks keyed by application id.
_CANCEL_EVENTS: dict[str, asyncio.Event] = {}
_RUNNING_TASKS: dict[str, asyncio.Task[Any]] = {}


class ApplicationCancelled(Exception):
    """Raised internally when the user cancels a queued or active run."""


def request_cancellation(application_id: str) -> bool:
    """Signal a running application to cancel. Returns True if it was active."""
    event = _CANCEL_EVENTS.get(application_id)
    if event is None:
        return False
    # Do not wake an approval wait here: the engine cancels the adapter task
    # directly so a paused review can never accidentally click Submit.
    event.set()
    return True


def is_application_running(application_id: str) -> bool:
    task = _RUNNING_TASKS.get(application_id)
    return bool(task and not task.done())


async def _await_or_cancel(awaitable: Any, cancel_event: asyncio.Event) -> Any:
    """Await a coroutine unless the run is cancelled first."""
    if cancel_event.is_set():
        if asyncio.iscoroutine(awaitable):
            awaitable.close()
        raise ApplicationCancelled()
    task = asyncio.ensure_future(awaitable)
    cancel_wait = asyncio.ensure_future(cancel_event.wait())
    try:
        done, _ = await asyncio.wait(
            {task, cancel_wait}, return_when=asyncio.FIRST_COMPLETED
        )
        if cancel_event.is_set() or cancel_wait in done:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
            raise ApplicationCancelled()
        return await task
    finally:
        if not cancel_wait.done():
            cancel_wait.cancel()
            try:
                await cancel_wait
            except (asyncio.CancelledError, Exception):
                pass


def get_approval_event(application_id: str) -> asyncio.Event:
    if application_id not in _APPROVAL_EVENTS:
        _APPROVAL_EVENTS[application_id] = asyncio.Event()
    return _APPROVAL_EVENTS[application_id]


def approve_application(application_id: str) -> bool:
    """Approve a paused application review run."""
    ev = _APPROVAL_EVENTS.get(application_id)
    if ev:
        ev.set()
        return True
    return False


def is_within_working_hours(db: Session | None = None) -> bool:
    """Check local time against the working-hours window from system_settings."""
    if os.getenv("AUTOJOB_TEST_MODE", "").lower() in ("1", "true", "yes"):
        return True

    cfg = read_system_settings(db).get("working_hours", {})
    start_s = str(cfg.get("start", "08:30"))
    end_s = str(cfg.get("end", "18:30"))
    raw_days = cfg.get("days", [0, 1, 2, 3, 4])
    try:
        days = {int(d) for d in raw_days}
    except (TypeError, ValueError):
        days = {0, 1, 2, 3, 4}

    now = datetime.now().astimezone()
    if now.weekday() not in days:
        return False
    return start_s <= now.strftime("%H:%M") <= end_s


class ApplicationEngine:
    """Orchestrates single-application runs with atomic gate checks."""

    def __init__(self, db: Session | None = None) -> None:
        self.db = db or SessionLocal()
        self._owns_session = db is None

    def close(self) -> None:
        if self._owns_session:
            self.db.close()

    def _settings(self) -> dict[str, Any]:
        return read_system_settings(self.db)

    def _autonomous_opt_in(self) -> bool:
        """Owner toggle lives in the system_settings row (UI writes there)."""
        from app.config import get_settings

        return bool(self._settings().get("autonomous_opt_in", False)) or bool(
            get_settings().autonomous_opt_in
        )

    def _linkedin_opt_in(self) -> bool:
        from app.config import get_settings

        return bool(self._settings().get("linkedin_opt_in", False)) or bool(
            get_settings().linkedin_opt_in
        )

    def check_safety_gates(
        self,
        job: Job,
        platform: str,
        override_working_hours: bool = False,
        exclude_application_id: str | None = None,
    ) -> None:
        """Atomically enforce caps, cooldown, working hours, and platform opt-ins."""
        cfg = self._settings()
        is_linkedin = "LINKEDIN" in (platform or "").upper() or "linkedin.com" in (
            job.application_url or job.job_url or ""
        ).lower()

        # 1. Working hours check
        if not override_working_hours and not is_within_working_hours(self.db):
            hours = cfg.get("working_hours", {})
            raise AppException(
                code="OUTSIDE_WORKING_HOURS",
                message=(
                    "Automated submissions only run during working hours "
                    f"({hours.get('start', '08:30')}-{hours.get('end', '18:30')} local)."
                ),
                status_code=400,
            )

        # 2. LinkedIn requires explicit persisted opt-in with typed acknowledgment.
        if is_linkedin and not self._linkedin_opt_in():
            raise AppException(
                code="LINKEDIN_NOT_OPTED_IN",
                message="LinkedIn automation requires explicit opt-in in Settings.",
                status_code=403,
            )

        # 3. Daily caps check (persisted Settings values; 0 means no applications).
        today_start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
        active_statuses = ["SUBMITTED", "APPLIED", "PAUSED_FOR_REVIEW", "QUEUED", "STARTING", "AUTOFILLING"]
        def _count(lane: str) -> int:
            stmt = select(func.count(Application.id)).where(
                Application.started_at >= today_start,
                Application.status.in_(active_statuses),
            )
            if exclude_application_id:
                stmt = stmt.where(Application.id != exclude_application_id)
            if lane == "linkedin":
                stmt = stmt.where(func.upper(Application.platform).contains("LINKEDIN"))
            elif lane == "ats":
                stmt = stmt.where(~func.upper(Application.platform).contains("LINKEDIN"))
            return self.db.execute(stmt).scalar() or 0

        caps = cfg.get("daily_caps", {})
        global_cap = max(0, int(caps.get("global", 20)))
        if _count("all") >= global_cap:
            raise AppException(
                code="DAILY_CAP_REACHED",
                message=f"Daily application cap of {global_cap} reached.",
                status_code=400,
            )

        if is_linkedin:
            li_cap = max(0, int(caps.get("linkedin", 25)))
            if _count("linkedin") >= li_cap:
                raise AppException(
                    code="LINKEDIN_CAP_REACHED",
                    message=f"LinkedIn daily safety limit of {li_cap} reached.",
                    status_code=400,
                )
        else:
            ats_cap = max(0, int(caps.get("ats", 40)))
            if _count("ats") >= ats_cap:
                raise AppException(
                    code="ATS_CAP_REACHED",
                    message=f"ATS daily safety limit of {ats_cap} reached.",
                    status_code=400,
                )

        # 4. Company cooldown from persisted settings.
        cooldown_days = max(1, int(cfg.get("company_cooldown_days", 14)))
        cutoff = datetime.now(timezone.utc) - timedelta(days=cooldown_days)
        recent_app = self.db.execute(
            select(Application.id).join(Job, Application.job_id == Job.id).where(
                func.lower(Job.company) == (job.company or "").lower(),
                Application.started_at >= cutoff,
                Application.status.in_(["SUBMITTED", "APPLIED", "PAUSED_FOR_REVIEW"]),
            )
        ).first()
        if recent_app:
            raise AppException(
                code="COOLDOWN_ACTIVE",
                message=f"{cooldown_days}-day company cooldown active for {job.company}.",
                status_code=400,
            )

    async def execute_application(
        self,
        application_id: str,
        override_working_hours: bool = False,
        fast_mode: bool = False,
    ) -> ApplicationSubmissionResult:
        """Run the end-to-end automation for an application.

        Autonomous submission is intentionally disabled for now: every run uses
        assisted review and stops for human approval before submitting.
        """
        app_record = self.db.query(Application).filter(Application.id == application_id).first()
        if not app_record:
            raise AppException(code="APPLICATION_NOT_FOUND", message="Application record not found", status_code=404)
        if app_record.status != "QUEUED":
            raise AppException(
                code="INVALID_STATE",
                message=f"Application {application_id} is {app_record.status}, not QUEUED",
                status_code=409,
            )

        job = self.db.query(Job).filter(Job.id == app_record.job_id).first()
        if not job:
            raise AppException(code="JOB_NOT_FOUND", message="Job not found", status_code=404)

        # Load profile
        profile_db = self.db.query(CandidateProfile).first()
        if not profile_db:
            raise AppException(code="PROFILE_NOT_CONFIGURED", message="Candidate profile not configured", status_code=400)
        profile_out = CandidateProfileOut.model_validate(profile_db)

        # Enforce safety gates. A gate refusal fails the queued row instead of
        # leaving it in the queue for the scheduler to retry forever.
        try:
            self.check_safety_gates(
                job,
                app_record.platform,
                override_working_hours=override_working_hours,
                exclude_application_id=app_record.id,
            )
        except AppException as exc:
            app_record.status = "FAILED"
            app_record.failure_stage = "SAFETY_GATE"
            app_record.failure_reason = f"{exc.code}: {exc.message}"
            app_record.completed_at = datetime.now(timezone.utc)
            self.db.commit()
            raise

        cancel_event = asyncio.Event()
        _CANCEL_EVENTS[application_id] = cancel_event
        current_task = asyncio.current_task()
        if current_task is not None:
            _RUNNING_TASKS[application_id] = current_task

        start_time = datetime.now(timezone.utc)
        app_record.status = "STARTING"
        job.status = "applying"
        self.db.commit()

        await telemetry_hub.broadcast({
            "event": "APPLICATION_STATUS_CHANGED",
            "application_id": app_record.id,
            "job_id": job.id,
            "status": "STARTING",
            "stage": "INITIAL_LOAD",
        })

        browser_manager = get_browser_manager()
        page = None
        hitl_task: asyncio.Task[Any] | None = None
        try:
            page = await _await_or_cancel(browser_manager.new_page(), cancel_event)
            app_url = job.application_url or job.job_url or "http://localhost:8000/mock_ats/index.html"
            logger.info("ApplicationEngine: Navigating to %s", app_url)
            await _await_or_cancel(page.goto(app_url, timeout=30000), cancel_event)

            app_record.status = "AUTOFILLING"
            self.db.commit()
            await telemetry_hub.broadcast({
                "event": "APPLICATION_STATUS_CHANGED",
                "application_id": app_record.id,
                "job_id": job.id,
                "status": "AUTOFILLING",
                "stage": "CONTACT_FIELDS",
            })

            # Select adapter
            html_content = await _await_or_cancel(page.content(), cancel_event)
            adapter = get_adapter_for_url(app_url, html_content)
            logger.info("Using adapter: %s for %s", adapter.platform_name, app_url)

            # Autonomous submission is disabled (coming soon). Always keep the
            # human review gate even if a legacy queued row says AUTONOMOUS.
            effective_mode = "ASSISTED_REVIEW"
            if app_record.submission_mode != "ASSISTED_REVIEW":
                logger.warning(
                    "Application %s requested %s but autonomous submission is disabled; using ASSISTED_REVIEW.",
                    app_record.id,
                    app_record.submission_mode,
                )
                app_record.submission_mode = "ASSISTED_REVIEW"
                self.db.commit()

            # Tailored resume path: use the job's latest tailored artifact (D1/D3)
            resume_path = None
            cover_letter_text = None
            latest_resume = None
            for tr in sorted(
                job.tailored_resumes, key=lambda t: t.created_at or datetime.min, reverse=True
            ):
                latest_resume = tr
                break
            if latest_resume is not None and latest_resume.resume_pdf_path:
                candidate_path = Path(latest_resume.resume_pdf_path)
                if not candidate_path.is_absolute():
                    candidate_path = Path.cwd() / candidate_path
                if candidate_path.is_file():
                    resume_path = candidate_path
                    logger.info("Application %s: using tailored resume %s", app_record.id, candidate_path)
            if latest_resume is not None:
                cover_letter_text = latest_resume.cover_letter_text

            approval_event = get_approval_event(app_record.id)

            def on_qa(qa_data: dict[str, Any]) -> None:
                asyncio.create_task(
                    telemetry_hub.broadcast({
                        "event": "QA_ANSWERED",
                        "application_id": app_record.id,
                        "question": qa_data["question_text"],
                        "answer": qa_data["answer_value"],
                        "tier": qa_data["resolution_tier"],
                        "confidence": qa_data["confidence_score"],
                    })
                )

            async def notify_hitl_pause() -> None:
                try:
                    for _ in range(120):
                        await asyncio.sleep(0.5)
                        if cancel_event.is_set():
                            return
                        if await page.locator("#step-review, .review-step, [data-test='step-review'], [data-testid='review-step']").count() > 0:
                            if app_record.status == "AUTOFILLING":
                                app_record.status = "PAUSED_FOR_REVIEW"
                                self.db.commit()
                            await telemetry_hub.broadcast({
                                "event": "APPLICATION_STATUS_CHANGED",
                                "application_id": app_record.id,
                                "job_id": job.id,
                                "status": "PAUSED_FOR_REVIEW",
                                "stage": "REVIEW_STEP",
                            })
                            await telemetry_hub.broadcast({
                                "event": "HITL_REVIEW_REQUIRED",
                                "application_id": app_record.id,
                                "job_id": job.id,
                                "company": job.company,
                                "title": job.title,
                            })
                            break
                except asyncio.CancelledError:
                    return
                except Exception as exc:
                    logger.debug("HITL review watcher stopped: %s", exc)

            hitl_task = asyncio.create_task(notify_hitl_pause())

            result = await _await_or_cancel(
                adapter.fill_and_submit(
                    page=page,
                    profile=profile_out,
                    resume_pdf_path=resume_path,
                    cover_letter=cover_letter_text,
                    submission_mode=effective_mode,
                    approval_event=approval_event,
                    on_qa_answered=on_qa,
                    fast_mode=fast_mode,
                ),
                cancel_event,
            )

            if cancel_event.is_set():
                raise ApplicationCancelled()

            # Defense in depth: never report SUBMITTED without real evidence.
            if result.status == "SUBMITTED" and not (result.confirmation_receipt or "").strip():
                logger.error(
                    "Application %s reported SUBMITTED without confirmation evidence; pausing for review.",
                    app_record.id,
                )
                result = ApplicationSubmissionResult(
                    status="PAUSED_FOR_REVIEW",
                    confirmation_receipt=None,
                    screenshot_path=result.screenshot_path,
                    failure_stage="FINAL_SUBMIT",
                    failure_reason="Submission reported without real confirmation evidence.",
                    qa_audit_records=result.qa_audit_records,
                )

            # Update DB with result
            end_time = datetime.now(timezone.utc)
            duration = int((end_time - start_time).total_seconds())

            app_record.status = result.status
            app_record.completed_at = end_time if result.status in ("SUBMITTED", "FAILED", "DISCARDED") else None
            app_record.duration_seconds = duration
            app_record.confirmation_receipt = result.confirmation_receipt
            app_record.screenshot_path = result.screenshot_path
            app_record.failure_stage = result.failure_stage
            app_record.failure_reason = result.failure_reason

            if result.status == "SUBMITTED":
                job.status = "applied"
            elif result.status == "FAILED":
                job.status = "failed"

            # Save QA audit records
            for rec in result.qa_audit_records:
                audit = QAAnswerAudit(
                    application_id=app_record.id,
                    question_text=rec["question_text"],
                    answer_value=str(rec["answer_value"]),
                    resolution_tier=rec["resolution_tier"],
                    confidence_score=rec["confidence_score"],
                    user_verified=rec.get("user_verified", False),
                )
                self.db.add(audit)

            self.db.commit()

            await telemetry_hub.broadcast({
                "event": "APPLICATION_STATUS_CHANGED",
                "application_id": app_record.id,
                "job_id": job.id,
                "status": result.status,
                "receipt": result.confirmation_receipt,
            })

            return result

        except ApplicationCancelled:
            logger.info("Application %s cancelled by user.", application_id)
            self._finish_cancelled(app_record, job, start_time)
            await telemetry_hub.broadcast({
                "event": "APPLICATION_STATUS_CHANGED",
                "application_id": app_record.id,
                "job_id": job.id,
                "status": "CANCELLED",
                "stage": "CANCELLED",
            })
            return ApplicationSubmissionResult(
                status="CANCELLED",
                failure_stage="CANCELLED",
                failure_reason="Cancelled by user",
            )
        except asyncio.CancelledError:
            logger.info("Application %s task cancelled.", application_id)
            self._finish_cancelled(app_record, job, start_time)
            raise
        except Exception as e:
            if cancel_event.is_set():
                logger.info("Application %s cancelled during cleanup: %s", application_id, e)
                self._finish_cancelled(app_record, job, start_time)
                return ApplicationSubmissionResult(
                    status="CANCELLED",
                    failure_stage="CANCELLED",
                    failure_reason="Cancelled by user",
                )
            logger.error("Application execution crashed: %s", e)
            app_record.status = "FAILED"
            app_record.failure_stage = "FINAL_SUBMIT"
            app_record.failure_reason = str(e)
            app_record.completed_at = datetime.now(timezone.utc)
            job.status = "failed"
            self.db.commit()
            return ApplicationSubmissionResult(
                status="FAILED",
                failure_stage="FINAL_SUBMIT",
                failure_reason=str(e),
            )
        finally:
            if hitl_task is not None:
                hitl_task.cancel()
                try:
                    await hitl_task
                except (asyncio.CancelledError, Exception):
                    pass
            if page:
                try:
                    await page.close()
                except Exception:
                    pass
            _CANCEL_EVENTS.pop(application_id, None)
            _RUNNING_TASKS.pop(application_id, None)
            _APPROVAL_EVENTS.pop(application_id, None)

    def _finish_cancelled(self, app_record: Application, job: Job, start_time: datetime) -> None:
        now = datetime.now(timezone.utc)
        app_record.status = "CANCELLED"
        app_record.completed_at = now
        app_record.duration_seconds = int((now - start_time).total_seconds())
        app_record.failure_stage = "CANCELLED"
        app_record.failure_reason = "Cancelled by user"
        app_record.confirmation_receipt = None
        if job.status == "applying":
            job.status = "ready_to_apply"
        self.db.commit()
