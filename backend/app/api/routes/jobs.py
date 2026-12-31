"""Jobs routes for JobSeeker (§7.2)."""

from __future__ import annotations

import json
import uuid
from datetime import datetime
from typing import List, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, Query, status
from sqlalchemy import desc
from sqlalchemy.orm import Session

from app.api.deps import PaginationParams, get_db
from app.crawler.registry import all_companies
from app.crawler.service import run_crawler_sweep
from app.errors import AppException
from app.models.job import Job, available_job
from app.models.settings import AppSetting
from app.scheduler import _companies_crawled_today, _load_crawl_settings
from app.schemas.job import (
    JobActionRequest,
    JobActionResponse,
    JobCrawlRequest,
    JobCrawlResponse,
    JobDetail,
    JobListItem,
    JobPage,
    JobSourceCreate,
    JobSourceItem,
    ParsedJobProfile,
    SalaryInfo,
    ScoreBreakdown,
    TailoredArtifactSummary,
)

router = APIRouter(prefix="/jobs", tags=["jobs"])


def _map_to_list_item(job: Job) -> JobListItem:
    sal = None
    if job.salary_info:
        try:
            sal_dict = json.loads(job.salary_info) if isinstance(job.salary_info, str) else job.salary_info
            if isinstance(sal_dict, dict):
                sal_dict.setdefault("min_amount", sal_dict.get("min"))
                sal_dict.setdefault("max_amount", sal_dict.get("max"))
                sal = SalaryInfo(**sal_dict)
        except Exception:
            pass

    return JobListItem(
        id=job.id,
        title=job.title,
        company=job.company,
        company_logo_url=job.company_logo_url,
        location=job.location,
        workplace_type=job.workplace_type,
        source=job.source,
        ats_provider=job.ats_provider,
        application_type=job.application_type,
        match_score=job.match_score,
        status=job.status,
        salary=sal,
        date_posted=job.date_posted,
        date_discovered=job.date_discovered,
    )


@router.get("", response_model=JobPage)
def list_jobs(
    status_filter: Optional[str] = Query(None, alias="status"),
    min_score: Optional[float] = Query(None),
    source: Optional[str] = Query(None),
    workplace_type: Optional[str] = Query(None),
    remote_only: Optional[bool] = Query(None),
    sort: str = Query("score", description="score | freshness"),
    pagination: PaginationParams = Depends(),
    db: Session = Depends(get_db),
) -> JobPage:
    query = db.query(Job)

    if status_filter:
        query = query.filter(Job.status == status_filter)
    if min_score is not None:
        query = query.filter(Job.match_score >= min_score)
    if source:
        query = query.filter(Job.source == source)
    if workplace_type:
        query = query.filter(Job.workplace_type == workplace_type)
    if remote_only:
        query = query.filter(Job.workplace_type == "remote")

    if sort == "freshness":
        query = query.order_by(desc(Job.date_discovered), Job.id)
    else:
        query = query.order_by(desc(Job.match_score), desc(Job.date_discovered), Job.id)

    total = query.count()
    items = query.offset(pagination.offset).limit(pagination.page_size).all()

    return JobPage(
        items=[_map_to_list_item(j) for j in items],
        total=total,
        page=pagination.page,
        page_size=pagination.page_size,
    )


@router.post("/crawl", response_model=JobCrawlResponse)
def trigger_crawl(
    background_tasks: BackgroundTasks,
    payload: Optional[JobCrawlRequest] = None,
    db: Session = Depends(get_db),
) -> JobCrawlResponse:
    sweep_id = str(uuid.uuid4())
    sources = payload.sources if payload else None
    _, daily_cap = _load_crawl_settings(db)
    remaining = max(0, daily_cap - _companies_crawled_today(db))
    if remaining == 0:
        raise AppException("cap_reached", f"Daily crawl cap reached ({daily_cap} companies)", 409)
    background_tasks.add_task(run_crawler_sweep, db, sources, remaining, sweep_id=sweep_id)
    return JobCrawlResponse(started=True, sweep_id=sweep_id)


@router.get("/sources", response_model=List[JobSourceItem])
def list_sources(db: Session = Depends(get_db)) -> List[JobSourceItem]:
    return [JobSourceItem(**item) for item in all_companies(db)]


def _save_source(db: Session, item: dict) -> None:
    setting = db.get(AppSetting, "company_sources")
    if setting is None:
        setting = AppSetting(key="company_sources", value=[])
        db.add(setting)
    sources = json.loads(setting.value) if isinstance(setting.value, str) else setting.value
    sources = [s for s in sources if s["company"].lower() != item["company"].lower()]
    setting.value = json.dumps([*sources, item])
    db.commit()


@router.post("/sources", response_model=JobSourceItem)
def add_source(payload: JobSourceCreate, db: Session = Depends(get_db)) -> JobSourceItem:
    from re import fullmatch

    name = payload.company.strip()
    tokens = {k: v.strip() for k, v in payload.model_dump(exclude={"company"}).items() if v}
    if not name or len(name) > 120 or not tokens or any(
        not fullmatch(r"[A-Za-z0-9_-]{1,120}", token) for token in tokens.values()
    ):
        raise AppException("validation_error", "Enter a company and valid board tokens", 422)
    existing = next((s for s in all_companies(db) if s["company"].lower() == name.lower()), {})
    item = {"company": name, **existing, **tokens, "enabled": True}
    item["providers"] = [
        key.removesuffix("_token")
        for key in ("greenhouse_token", "lever", "ashby", "workday")
        if item.get(key)
    ]
    _save_source(db, item)
    return JobSourceItem(**item)


@router.delete("/sources/{company}", status_code=status.HTTP_200_OK)
def delete_source(company: str, db: Session = Depends(get_db)) -> dict:
    # Retain a disabled override so a bundled board cannot reappear on restart.
    for item in all_companies(db):
        if item["company"].lower() == company.lower():
            _save_source(db, {**item, "enabled": False})
            break
    return {"status": "ok", "deleted": company}


@router.get("/{id}", response_model=JobDetail)
def get_job(id: str, db: Session = Depends(get_db)) -> JobDetail:
    job = db.query(Job).filter(Job.id == id).first()
    if not job:
        raise AppException(
            code="job_not_found",
            message=f"Job {id} does not exist",
            status_code=status.HTTP_404_NOT_FOUND,
        )

    base = _map_to_list_item(job)

    # Parsed JD
    parsed = None
    if job.job_metadata and "parsed" in job.job_metadata:
        try:
            parsed = ParsedJobProfile(**job.job_metadata["parsed"])
        except Exception:
            pass

    # Local keyword scores have no advanced component breakdown.
    score_breakdown = None
    meta = job.job_metadata or {}
    if job.match_score is not None and meta.get("worker_scored") and meta.get("hard_gate") and meta.get("score_components"):
        score_breakdown = ScoreBreakdown(
            final=job.match_score,
            hard_gate=meta["hard_gate"],
            components=meta["score_components"],
            matched_skills=meta.get("matched_skills", []),
            missing_skills=meta.get("missing_skills", []),
            degraded=meta.get("degraded", False),
        )

    # Tailored artifacts (latest verified resume for this job)
    tailored = None
    latest_resume = None
    for tr in sorted(job.tailored_resumes, key=lambda t: t.created_at or datetime.min, reverse=True):
        latest_resume = tr
        break
    if latest_resume is not None and latest_resume.fact_check_status == "PASSED":
        tailored = TailoredArtifactSummary(
            resume_pdf_url=f"/api/v1/matcher/resume/{job.id}",
            cover_letter_txt=f"/api/v1/matcher/cover-letter/{job.id}?format=txt",
            cover_letter_pdf_url=f"/api/v1/matcher/cover-letter/{job.id}?format=pdf" if latest_resume.cover_letter_pdf_path else None,
            fact_check_status=latest_resume.fact_check_status or "PASSED",
            created_at=latest_resume.created_at or job.date_discovered,
        )

    return JobDetail(
        **base.model_dump(),
        description_clean=job.description_clean,
        parsed=parsed,
        score_breakdown=score_breakdown,
        tailored=tailored,
    )


@router.post("/{id}/action", response_model=JobActionResponse)
def job_action(id: str, payload: JobActionRequest, db: Session = Depends(get_db)) -> JobActionResponse:
    job = db.query(Job).filter(Job.id == id).first()
    if not job:
        raise AppException(
            code="job_not_found",
            message=f"Job {id} does not exist",
            status_code=status.HTTP_404_NOT_FOUND,
        )

    action = payload.action.lower()
    transitions = {"approve": "ready_to_apply", "skip": "skipped", "archive": "archived", "tailor": "tailoring"}
    if action not in transitions:
        raise AppException("validation_error", f"Unknown action: {payload.action}", 400)
    meta = dict(job.job_metadata or {})
    if action == "skip":
        meta["manual_skip"] = True
    else:
        meta.pop("manual_skip", None)
    changed = db.query(Job).filter(
        Job.id == id, Job.status == job.status, available_job()
    ).update({Job.status: transitions[action], Job.job_metadata: meta}, synchronize_session=False)
    if not changed:
        raise AppException("invalid_state", "Job changed or already has an application", 409)
    db.commit()
    return JobActionResponse(id=id, status=transitions[action])
