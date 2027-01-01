"""Matcher and tailoring artifact routes for JobSeeker (§7.3)."""

from __future__ import annotations

import os
import uuid
from typing import List, Optional

from fastapi import APIRouter, Depends, Query, Response, status
from fastapi.responses import FileResponse, PlainTextResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.api.deps import get_db
from app.api.routes.profile import get_profile
from app.config import get_settings
from app.errors import AppException
from app.matcher.cover_letter import generate_cover_letter
from app.matcher.extract import extract_job_profile
from app.matcher.render import (
    render_and_verify_resume,
    render_cover_letter,
    to_typst_code,
)
from app.matcher.service import score_job
from app.matcher.tailor import tailor_resume
from app.models.job import Job, TailoredResume
from app.schemas.job import HardGateDetail, ScoreComponents

router = APIRouter(prefix="/matcher", tags=["matcher"])


class TailorResponse(BaseModel):
    fact_check_status: str = "PASSED"
    resume_pdf_url: str
    cover_letter_pdf_url: Optional[str] = None
    selected_bullet_ids: List[str] = []


class ScoreJobResponse(BaseModel):
    job_id: str
    status: str
    match_score: Optional[float] = None
    match_reasons: List[str] = []
    components: ScoreComponents
    hard_gate: HardGateDetail
    matched_skills: List[str] = []
    missing_skills: List[str] = []


@router.post("/score/{job_id}", response_model=ScoreJobResponse)
async def rescore_job(job_id: str, db: Session = Depends(get_db)) -> ScoreJobResponse:
    """Manually re-score one job with the current candidate profile."""
    job = db.query(Job).filter(Job.id == job_id).first()
    if not job:
        raise AppException(
            code="job_not_found",
            message=f"Job {job_id} does not exist",
            status_code=status.HTTP_404_NOT_FOUND,
        )

    result = await score_job(db, job, force=True)
    return ScoreJobResponse(**result)


@router.post("/tailor/{job_id}", response_model=TailorResponse)
async def tailor_for_job(job_id: str, db: Session = Depends(get_db)) -> TailorResponse:
    job = db.query(Job).filter(Job.id == job_id).first()
    if not job:
        raise AppException(
            code="job_not_found",
            message=f"Job {job_id} does not exist",
            status_code=status.HTTP_404_NOT_FOUND,
        )

    if job.status in {"applying", "applied"}:
        raise AppException("invalid_state", "Application already started", 409)
    original_status = job.status
    parsed = await extract_job_profile(job.description_clean)
    profile = get_profile(db)
    tailored_data = tailor_resume(profile, job_id, parsed)
    if tailored_data.fact_check_status != "PASSED":
        raise AppException("fact_check_failed", "Review the selected résumé bullets", 422)

    out_dir = get_settings().output_dir / "resumes"
    out_dir.mkdir(parents=True, exist_ok=True)
    revision = uuid.uuid4()
    pdf_path = out_dir / f"resume_{revision}.pdf"
    letter_path = out_dir / f"letter_{revision}.pdf"
    top_bullet = next((
        bullet for item in [*tailored_data.experiences, *tailored_data.projects]
        for bullet in item["bullets"]
    ), "")
    cl_text = generate_cover_letter(
        candidate_name=profile.full_name,
        job_title=job.title,
        company_name=job.company,
        top_bullet=top_bullet,
    )

    # A failed render must not overwrite a previously verified document.
    try:
        render_and_verify_resume(tailored_data, pdf_path)
        render_cover_letter(cl_text, letter_path)
        changed = db.query(Job).filter_by(id=job_id, status=original_status).update(
            {Job.status: "ready_to_apply"}
        )
        if not changed:
            raise AppException("invalid_state", "Job changed during tailoring", 409)
        row = _latest_resume(db, job_id)
        if row is None:
            row = TailoredResume(job_id=job_id, candidate_id=profile.id)
            db.add(row)
        row.selected_bullet_ids = tailored_data.selected_bullet_ids
        row.tailored_summary = tailored_data.summary_sentence
        row.skills_ordering = [s for skills in tailored_data.skills_by_category.values() for s in skills]
        row.typst_source = to_typst_code(tailored_data)
        row.resume_pdf_path = str(pdf_path)
        row.cover_letter_text = cl_text
        row.cover_letter_pdf_path = str(letter_path)
        row.fact_check_status = tailored_data.fact_check_status
        db.commit()
    except Exception:
        db.rollback()
        pdf_path.unlink(missing_ok=True)
        letter_path.unlink(missing_ok=True)
        raise

    return TailorResponse(
        fact_check_status=tailored_data.fact_check_status,
        resume_pdf_url=f"/api/v1/matcher/resume/{job_id}",
        cover_letter_pdf_url=f"/api/v1/matcher/cover-letter/{job_id}?format=pdf",
        selected_bullet_ids=tailored_data.selected_bullet_ids,
    )


def _latest_resume(db: Session, job_id: str) -> TailoredResume | None:
    return (db.query(TailoredResume).filter_by(job_id=job_id)
            .order_by(TailoredResume.created_at.desc()).first())


def _verified_resume(db: Session, job_id: str) -> TailoredResume:
    if db.get(Job, job_id) is None:
        raise AppException("job_not_found", f"Job {job_id} does not exist", 404)
    row = _latest_resume(db, job_id)
    if not row or row.fact_check_status != "PASSED":
        raise AppException("not_found", "Tailor a verified résumé first", 404)
    return row


def _pdf(path: str | None) -> FileResponse:
    if not path or not os.path.isfile(path):
        raise AppException("not_found", "PDF unavailable. Tailor the job again.", 404)
    return FileResponse(path, media_type="application/pdf")


@router.get("/resume/{job_id}")
def get_tailored_resume(job_id: str, db: Session = Depends(get_db)) -> Response:
    return _pdf(_verified_resume(db, job_id).resume_pdf_path)


@router.get("/cover-letter/{job_id}")
def get_cover_letter(
    job_id: str,
    format: str = Query("txt", pattern="^(txt|pdf)$"),
    db: Session = Depends(get_db),
) -> Response:
    tailored = _verified_resume(db, job_id)
    if format == "txt":
        return PlainTextResponse(tailored.cover_letter_text)
    return _pdf(tailored.cover_letter_pdf_path)
