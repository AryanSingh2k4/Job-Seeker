"""Applications routes for JobSeeker (§7.4)."""

from __future__ import annotations

import logging
import os
import uuid
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, BackgroundTasks, Depends, Query, Response, status
from fastapi.responses import FileResponse
from sqlalchemy import desc, func, insert, literal, select
from sqlalchemy.orm import Session

from app.api.deps import PaginationParams, get_db
from app.applier.engine import (
    ApplicationEngine,
    request_cancellation,
)
from app.applier.engine import (
    approve_application as set_approval,
)
from app.errors import AppException
from app.models.application import Application, AuditLog, QAAnswerAudit
from app.models.job import Job, available_job
from app.schemas.application import (
    ApplicationActionResponse,
    ApplicationDetail,
    ApplicationListItem,
    ApplicationPage,
    ApplicationStartResponse,
    ApplicationStats,
    AuditLogItem,
    QAAnswerAuditItem,
)

router = APIRouter(prefix="/applications", tags=["applications"])


def _map_app_list_item(app: Application, job: Optional[Job] = None) -> ApplicationListItem:
    company = job.company if job else "Unknown Company"
    title = job.title if job else "Unknown Role"
    screenshot_url = f"/api/v1/applications/{app.id}/screenshot" if app.screenshot_path else None

    return ApplicationListItem(
        id=app.id,
        job_id=app.job_id,
        company=company,
        title=title,
        platform=app.platform,
        submission_mode=app.submission_mode or "ASSISTED_REVIEW",
        status=app.status,
        started_at=app.started_at,
        completed_at=app.completed_at,
        duration_seconds=app.duration_seconds or 0,
        confirmation_receipt=app.confirmation_receipt,
        screenshot_path=screenshot_url,
        failure_stage=app.failure_stage,
        failure_reason=app.failure_reason,
    )


@router.get("", response_model=ApplicationPage)
def list_applications(
    status_filter: Optional[str] = Query(None, alias="status"),
    platform: Optional[str] = Query(None),
    pagination: PaginationParams = Depends(),
    db: Session = Depends(get_db),
) -> ApplicationPage:
    query = db.query(Application)
    if status_filter:
        query = query.filter(Application.status == status_filter)
    if platform:
        query = query.filter(func.upper(Application.platform) == platform.upper())

    query = query.order_by(desc(Application.started_at))
    total = query.count()
    apps = query.offset(pagination.offset).limit(pagination.page_size).all()

    # Pre-fetch jobs
    job_ids = [a.job_id for a in apps]
    jobs = {j.id: j for j in db.query(Job).filter(Job.id.in_(job_ids)).all()} if job_ids else {}

    items = [_map_app_list_item(a, jobs.get(a.job_id)) for a in apps]
    return ApplicationPage(
        items=items,
        total=total,
        page=pagination.page,
        page_size=pagination.page_size,
    )


@router.get("/stats", response_model=ApplicationStats)
def get_application_stats(db: Session = Depends(get_db)) -> ApplicationStats:
    total = db.query(func.count(Application.id)).scalar() or 0
    submitted = db.query(func.count(Application.id)).filter(Application.status.in_(["SUBMITTED", "APPLIED"])).scalar() or 0
    failed = db.query(func.count(Application.id)).filter(Application.status == "FAILED").scalar() or 0
    paused = db.query(func.count(Application.id)).filter(Application.status == "PAUSED_FOR_REVIEW").scalar() or 0
    blocked = db.query(func.count(Application.id)).filter(Application.status.in_(["BLOCKED", "CAPTCHA_BLOCKED"])).scalar() or 0

    platform_counts = db.query(Application.platform, func.count(Application.id)).group_by(Application.platform).all()
    by_plat = {p: count for p, count in platform_counts}

    avg_duration = db.query(func.avg(Application.duration_seconds)).filter(Application.duration_seconds > 0).scalar() or 0.0

    return ApplicationStats(
        total_applications=total,
        submitted_count=submitted,
        failed_count=failed,
        paused_count=paused,
        blocked_count=blocked,
        by_platform=by_plat,
        average_duration_seconds=float(avg_duration),
    )


@router.get("/export")
def export_applications_csv(db: Session = Depends(get_db)) -> Response:
    import csv
    import io
    apps = db.query(Application).order_by(desc(Application.started_at)).all()
    job_ids = [a.job_id for a in apps]
    jobs = {j.id: j for j in db.query(Job).filter(Job.id.in_(job_ids)).all()} if job_ids else {}

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow([
        "id", "job_id", "company", "title", "platform", "submission_mode",
        "status", "started_at", "completed_at", "duration_seconds",
        "confirmation_receipt", "failure_stage", "failure_reason",
    ])

    for a in apps:
        job = jobs.get(a.job_id)
        fields = [
            a.id,
            a.job_id,
            job.company if job else "",
            job.title if job else "",
            a.platform,
            a.submission_mode,
            a.status,
            a.started_at.isoformat() if a.started_at else "",
            a.completed_at.isoformat() if a.completed_at else "",
            a.duration_seconds or 0,
            a.confirmation_receipt or "",
            a.failure_stage or "",
            a.failure_reason or "",
        ]
        writer.writerow([
            "'" + value if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@"))
            else value for value in fields
        ])

    csv_data = output.getvalue()
    return Response(
        content=csv_data,
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="applications.csv"'},
    )


@router.get("/{id}", response_model=ApplicationDetail)
def get_application(id: str, db: Session = Depends(get_db)) -> ApplicationDetail:
    app = db.query(Application).filter(Application.id == id).first()
    if not app:
        raise AppException(
            code="application_not_found",
            message=f"Application {id} does not exist",
            status_code=status.HTTP_404_NOT_FOUND,
        )

    job = db.query(Job).filter(Job.id == app.job_id).first()
    base = _map_app_list_item(app, job)

    qa_rows = db.query(QAAnswerAudit).filter(QAAnswerAudit.application_id == id).all()
    qa_answers = [
        QAAnswerAuditItem(
            id=q.id,
            question_text=q.question_text,
            answer_value=q.answer_value,
            resolution_tier=q.resolution_tier,
            confidence_score=q.confidence_score,
            user_verified=q.user_verified,
            timestamp=q.timestamp,
        )
        for q in qa_rows
    ]

    events_rows = (
        db.query(AuditLog)
        .filter(AuditLog.entity_type == "application", AuditLog.entity_id == id)
        .order_by(AuditLog.timestamp)
        .all()
    )
    events = [
        AuditLogItem(
            id=e.id,
            entity_type=e.entity_type,
            entity_id=e.entity_id,
            event_type=e.event_type,
            severity=e.severity,
            message=e.message,
            details=e.details or {},
            timestamp=e.timestamp,
        )
        for e in events_rows
    ]

    return ApplicationDetail(
        **base.model_dump(),
        qa_answers=qa_answers,
        events=events,
    )


@router.get("/{id}/screenshot")
def get_application_screenshot(id: str, db: Session = Depends(get_db)) -> Response:
    app = db.query(Application).filter(Application.id == id).first()
    if not app or not app.screenshot_path or not os.path.isfile(app.screenshot_path):
        raise AppException("screenshot_not_found", "No screenshot available", 404)

    return FileResponse(app.screenshot_path, media_type="image/png")


@router.post("/start/{job_id}", response_model=ApplicationStartResponse)
def start_application(
    job_id: str,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    requested_mode: Optional[str] = None,
) -> ApplicationStartResponse:
    job = db.query(Job).filter(Job.id == job_id).first()
    if not job:
        raise AppException(
            code="job_not_found",
            message=f"Job {job_id} does not exist",
            status_code=status.HTTP_404_NOT_FOUND,
        )

    apply_url = (job.application_url or job.source_url or "").lower()
    platform = "LINKEDIN" if "linkedin.com" in apply_url else (
        job.ats_provider.upper() if job.ats_provider else "GREENHOUSE"
    )
    # Autonomous submission is coming soon and disabled: every run starts in
    # assisted review and stops for explicit human approval.
    submission_mode = "ASSISTED_REVIEW"

    if requested_mode == "autonomous":
        raise AppException("MODE_CHANGED", "Autonomous mode unavailable. Refresh the job.", 409)
    if requested_mode not in (None, "assisted"):
        raise AppException("INVALID_MODE", "Invalid submission mode", 400)

    app_id = str(uuid.uuid4())
    # Check and reserve in a single SQLite statement, including across worker processes.
    result = db.execute(insert(Application).from_select(
        ["id", "job_id", "platform", "submission_mode", "status"],
        select(literal(app_id), Job.id, literal(platform), literal(submission_mode), literal("QUEUED"))
        .where(Job.id == job_id, Job.status == "ready_to_apply", available_job()),
    ))
    if not result.rowcount:
        raise AppException("INVALID_STATE", "Shortlist the job and check for existing applications", 409)
    db.commit()

    async def _run() -> None:
        engine = ApplicationEngine()
        try:
            await engine.execute_application(app_id)
        except Exception:
            logging.getLogger(__name__).exception("Could not start application %s", app_id)
        finally:
            engine.close()

    background_tasks.add_task(_run)
    return ApplicationStartResponse(application_id=app_id, status="QUEUED")


CANCELLABLE_STATUSES = {
    "QUEUED",
    "STARTING",
    "AUTOFILLING",
    "PAUSED_FOR_REVIEW",
}


@router.post("/approve/{id}", response_model=ApplicationActionResponse)
async def approve_application(id: str, db: Session = Depends(get_db)) -> ApplicationActionResponse:
    app = db.query(Application).filter(Application.id == id).first()
    if not app:
        raise AppException(
            code="application_not_found",
            message=f"Application {id} does not exist",
            status_code=status.HTTP_404_NOT_FOUND,
        )
    if app.status != "PAUSED_FOR_REVIEW":
        raise AppException(
            code="INVALID_STATE",
            message=f"Application {id} is {app.status}, not PAUSED_FOR_REVIEW",
            status_code=status.HTTP_409_CONFLICT,
        )

    # Wake the live run; the adapter will submit and the engine will only mark
    # SUBMITTED after receiving real ATS confirmation evidence.
    if not set_approval(id):
        raise AppException(
            code="INVALID_STATE",
            message="Review run is no longer active; start the application again.",
            status_code=status.HTTP_409_CONFLICT,
        )
    return ApplicationActionResponse(status="RESUMING")


@router.post("/abort/{id}", response_model=ApplicationActionResponse)
async def abort_application(id: str, db: Session = Depends(get_db)) -> ApplicationActionResponse:
    app = db.query(Application).filter(Application.id == id).first()
    if not app:
        raise AppException(
            code="application_not_found",
            message=f"Application {id} does not exist",
            status_code=status.HTTP_404_NOT_FOUND,
        )
    if app.status not in CANCELLABLE_STATUSES:
        raise AppException(
            code="INVALID_STATE",
            message=f"Application {id} is {app.status} and cannot be cancelled",
            status_code=status.HTTP_409_CONFLICT,
        )

    # Signal the in-flight engine task (if any) to stop, close its page, and
    # preserve evidence. The browser stays open for other runs.
    request_cancellation(id)

    now = datetime.now(timezone.utc)
    app.status = "CANCELLED"
    app.completed_at = now
    app.failure_stage = "CANCELLED"
    app.failure_reason = "Cancelled by user"
    app.confirmation_receipt = None
    job = db.query(Job).filter(Job.id == app.job_id).first()
    if job and job.status == "applying":
        job.status = "ready_to_apply"
    db.commit()
    return ApplicationActionResponse(status="CANCELLED")
