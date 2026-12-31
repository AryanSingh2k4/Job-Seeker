"""Matcher queue processing service for JobSeeker (§6.2)."""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.errors import AppException
from app.matcher.extract import extract_job_profile
from app.matcher.score import compute_match_score
from app.models.job import Job
from app.schemas.job import ParsedJobProfile, ScoreBreakdown

logger = logging.getLogger(__name__)

# Statuses owned by the user/applier workflow. Scoring may refresh the stored
# score/metadata for these jobs, but must never overwrite their lifecycle state.
PROTECTED_STATUSES = frozenset(
    {"ready_to_apply", "applied", "applying", "tailoring", "archived"}
)

# Statuses eligible for worker scoring: explicit queue entries plus Rust-native
# discovery output ("discovered"/"scored" from local keyword scoring).
SCORE_QUEUE_STATUSES = ("score_queued", "discovered", "scored")

# Statuses whose worker score becomes stale when the candidate profile changes.
RESCORE_STATUSES = ("discovered", "scored", "skipped", "score_queued")

SCORE_THRESHOLD = 65.0


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _load_candidate_profile(db: Session):
    """Import lazily to avoid a circular import with the profile routes."""
    from app.api.routes.profile import get_profile

    return get_profile(db)


def _build_match_reasons(
    breakdown: ScoreBreakdown, parsed: ParsedJobProfile
) -> list[str]:
    """Build human-readable match reasons for UI display."""
    reasons: list[str] = [f"score={breakdown.final}"]
    if breakdown.hard_gate.passed:
        reasons.append("hard_gate=passed")
    else:
        reasons.append("hard_gate=failed")
        for gate_reason in breakdown.hard_gate.reasons:
            reasons.append(f"hard_gate_reason={gate_reason}")

    reasons.append(
        "matched_skills="
        + (", ".join(breakdown.matched_skills) if breakdown.matched_skills else "none")
    )
    reasons.append(
        "missing_skills="
        + (", ".join(breakdown.missing_skills) if breakdown.missing_skills else "none")
    )
    if breakdown.hard_gate.passed and breakdown.final < SCORE_THRESHOLD:
        reasons.append(
            f"score_below_threshold ({breakdown.final} < {SCORE_THRESHOLD:g})"
        )
    return reasons


def _job_score_summary(job: Job) -> dict[str, Any]:
    meta = dict(job.job_metadata or {})
    return {
        "job_id": job.id,
        "status": job.status,
        "match_score": job.match_score,
        "match_reasons": list(job.match_reasons or []),
        "components": meta.get("score_components", {}),
        "hard_gate": meta.get("hard_gate", {"passed": False, "reasons": []}),
        "matched_skills": meta.get("matched_skills", []),
        "missing_skills": meta.get("missing_skills", []),
    }


async def score_job(db: Session, job: Job, force: bool = True) -> dict[str, Any]:
    """Score one job with the composite matcher and persist the result.

    ``force=False`` leaves already worker-scored jobs untouched (used by the
    queue loop); the manual rescore route uses ``force=True``. Protected user
    statuses keep their lifecycle state while score fields are refreshed.
    """
    meta = dict(job.job_metadata or {})
    if not force and meta.get("worker_scored") is True:
        return _job_score_summary(job)

    try:
        candidate_profile = _load_candidate_profile(db)
    except AppException as exc:
        if exc.code in {"not_found", "validation_error"}:
            raise AppException(
                code="validation_error",
                message="No candidate profile configured; save a profile before scoring",
                status_code=422,
            ) from exc
        raise
    if candidate_profile is None:
        raise AppException(
            code="validation_error",
            message="No candidate profile configured; save a profile before scoring",
            status_code=422,
        )

    parsed = await extract_job_profile(job.description_clean)
    # Extraction can await an external service while the desktop updates the job.
    db.refresh(job)
    if not force and (job.status not in SCORE_QUEUE_STATUSES or job.job_metadata.get("worker_scored")):
        return _job_score_summary(job)
    breakdown = compute_match_score(parsed, _load_candidate_profile(db))

    if job.status not in PROTECTED_STATUSES and not job.job_metadata.get("manual_skip"):
        if not breakdown.hard_gate.passed or breakdown.final < SCORE_THRESHOLD:
            job.status = "skipped"
        else:
            job.status = "scored"

    job.match_score = breakdown.final
    job.skills_required = parsed.required_hard_skills
    job.match_reasons = _build_match_reasons(breakdown, parsed)

    meta = dict(job.job_metadata or {})
    meta.update(
        {
            "worker_scored": True,
            "score_source": "worker",
            "degraded": breakdown.degraded,
            "score_components": breakdown.components.model_dump(),
            "hard_gate": breakdown.hard_gate.model_dump(),
            "matched_skills": list(breakdown.matched_skills),
            "missing_skills": list(breakdown.missing_skills),
            "scored_at": _utcnow_iso(),
            "parsed": parsed.model_dump(),
        }
    )
    meta.pop("needs_rescore", None)
    meta.pop("score_attempts", None)
    job.job_metadata = meta

    db.commit()
    db.refresh(job)
    return _job_score_summary(job)


async def process_score_queue(db: Session, batch_size: int = 5) -> int:
    """Process pending score jobs, compute compatibility, and triage.

    Picks up explicit ``score_queued`` jobs as well as jobs written by the Rust
    desktop discovery flow (``discovered``/``scored``) that have not yet been
    scored by the advanced worker matcher.
    """
    # Never score/triage jobs until a candidate profile exists.
    try:
        profile = _load_candidate_profile(db)
    except Exception:
        logger.info("No candidate profile configured; score queue skipped")
        return 0
    if profile is None:
        logger.info("No candidate profile configured; score queue skipped")
        return 0

    worker_scored_flag = func.coalesce(
        func.json_extract(Job.job_metadata, "$.worker_scored"), 0
    )
    jobs = (
        db.query(Job)
        .filter(Job.status.in_(SCORE_QUEUE_STATUSES))
        .filter(worker_scored_flag != 1)
        .order_by(Job.date_discovered.asc())
        .limit(batch_size)
        .all()
    )
    if not jobs:
        return 0

    processed = 0
    for job in jobs:
        try:
            await score_job(db, job, force=False)
            processed += 1
        except Exception as exc:
            db.rollback()
            logger.error("Error scoring job %s: %s", job.id, exc)
            if job.status not in SCORE_QUEUE_STATUSES:
                continue
            # Poison-pill guard: after 3 failed attempts, retire the job so it
            # cannot starve the queue forever.
            meta = dict(job.job_metadata or {})
            attempts = int(meta.get("score_attempts", 0)) + 1
            meta["score_attempts"] = attempts
            if attempts >= 3:
                job.status = "failed"
                job.match_reasons = [
                    f"scoring failed after {attempts} attempts: {exc}"
                ]
                logger.warning(
                    "Job %s retired after %d scoring attempts", job.id, attempts
                )
            job.job_metadata = meta
            db.commit()

    db.commit()
    return processed


def invalidate_worker_scores(db: Session) -> int:
    """Queue existing non-protected jobs to be re-scored after a profile edit.

    Protected user/applier statuses are left untouched. Returns the number of
    jobs re-queued.
    """
    jobs = (
        db.query(Job)
        .filter(Job.status.in_(RESCORE_STATUSES))
        .filter((Job.status != "skipped") | (
            (func.json_extract(Job.job_metadata, "$.worker_scored") == 1)
            & (func.coalesce(func.json_extract(Job.job_metadata, "$.manual_skip"), 0) == 0)
        ))
        .all()
    )
    for job in jobs:
        meta = dict(job.job_metadata or {})
        meta["worker_scored"] = False
        meta["needs_rescore"] = True
        job.job_metadata = meta
        job.status = "score_queued"
    db.commit()
    logger.info("invalidated worker scores for %d jobs", len(jobs))
    return len(jobs)
