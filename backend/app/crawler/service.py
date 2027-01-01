"""Crawler orchestration service for JobSeeker (§6.1)."""

from __future__ import annotations

import json
import logging
import uuid
from typing import Any, Dict, List, Optional

import httpx
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.crawler.models import RawJobPosting
from app.crawler.pipeline.canonicalize import (
    canonicalize_url,
    detect_application_type,
    detect_ats_provider,
)
from app.crawler.pipeline.dedup import check_duplicate
from app.crawler.pipeline.fingerprint import (
    compute_semantic_fingerprint,
    compute_url_fingerprint,
)
from app.crawler.pipeline.prefilter import run_prefilter
from app.crawler.pipeline.sanitize import sanitize_job_description
from app.crawler.registry import get_active_companies
from app.crawler.sources.ashby import fetch_ashby_jobs
from app.crawler.sources.greenhouse import fetch_greenhouse_jobs
from app.crawler.sources.lever import fetch_lever_jobs
from app.models.candidate import CandidateProfile
from app.models.job import Job
from app.ws.telemetry import hub

logger = logging.getLogger(__name__)


def _ensure_visits(db: Session) -> None:
    # Same table and local calendar day as the Rust scheduler.
    db.execute(text("""
        CREATE TABLE IF NOT EXISTS native_visits (
            day TEXT, company TEXT COLLATE NOCASE, PRIMARY KEY(day, company)
        )
    """))


def companies_crawled_today(db: Session) -> int:
    _ensure_visits(db)
    return db.scalar(text("""
        SELECT count(*) FROM native_visits WHERE day=date('now','localtime')
    """))


def _reserve(db: Session, company: str, daily_cap: int) -> bool:
    result = db.execute(text("""
        INSERT OR IGNORE INTO native_visits(day, company)
        SELECT date('now','localtime'), :company
        WHERE (SELECT count(*) FROM native_visits WHERE day=date('now','localtime')) < :cap
    """), {"company": company, "cap": daily_cap})
    db.commit()  # Never hold the write lock during network I/O.
    return result.rowcount == 1


async def run_crawler_sweep(
    db: Session,
    requested_sources: Optional[List[str]] = None,
    company_limit: Optional[int] = None,
    *,
    sweep_id: str | None = None,
) -> Dict[str, Any]:
    """Execute job discovery sweep across configured company ATS boards."""
    from app.scheduler import _load_crawl_settings

    sweep_id = sweep_id or str(uuid.uuid4())
    logger.info("Starting crawler sweep %s", sweep_id)

    profile_row = db.query(CandidateProfile).first()
    candidate_profile = None
    if profile_row:
        candidate_profile = {
            "requires_sponsorship": profile_row.requires_sponsorship,
            "target_salary_min": profile_row.target_salary_min,
            "target_preferences": profile_row.target_preferences or {},
        }

    companies = get_active_companies(db)
    _, daily_cap = _load_crawl_settings(db)
    _ensure_visits(db)
    last = dict(db.execute(text(
        "SELECT lower(company), max(day) FROM native_visits GROUP BY lower(company)"
    )).all())
    companies.sort(key=lambda c: last.get(c["company"].lower(), ""))
    visited = 0
    raw_postings: List[RawJobPosting] = []

    async with httpx.AsyncClient(timeout=20.0) as client:
        for c in companies:
            cname = c.get("company", "")
            if company_limit is not None and visited >= company_limit:
                break
            boards = [
                (provider, c.get(key), fetch)
                for provider, key, fetch in (
                    ("greenhouse", "greenhouse_token", fetch_greenhouse_jobs),
                    ("lever", "lever", fetch_lever_jobs),
                    ("ashby", "ashby", fetch_ashby_jobs),
                )
                if c.get(key) and (not requested_sources or provider in requested_sources)
                and provider in c.get("providers", [provider])
            ]
            if not boards or not _reserve(db, cname, daily_cap):
                continue
            visited += 1
            for provider, token, fetch in boards:
                try:
                    raw_postings.extend(await fetch(token, cname, client))
                except Exception as exc:
                    logger.error("%s error for %s: %s", provider, cname, exc)

    new_jobs_count = 0
    duplicate_count = 0
    filtered_count = 0

    pending = set()
    for raw in raw_postings:
        canonical = canonicalize_url(raw.application_url or raw.source_url)
        ats_provider = detect_ats_provider(canonical) or raw.source
        app_type = detect_application_type(canonical, raw.source)

        url_fp = compute_url_fingerprint(canonical)
        sem_fp = compute_semantic_fingerprint(raw.company, raw.title, raw.workplace_type)

        if url_fp in pending or check_duplicate(db, url_fp, sem_fp)[0]:
            duplicate_count += 1
            continue

        clean_desc = sanitize_job_description(raw.description_raw)

        max_sal = raw.salary_raw.get("max") if raw.salary_raw else None
        passed, reject_reason = run_prefilter(
            title=raw.title,
            description_text=clean_desc,
            workplace_type=raw.workplace_type,
            salary_max=max_sal,
            candidate_profile=candidate_profile,
        )

        job_status = "score_queued" if passed else "filtered_out"
        if not passed:
            filtered_count += 1
        else:
            new_jobs_count += 1

        job_entry = Job(
            id=str(uuid.uuid4()),
            fingerprint=url_fp,
            source=raw.source,
            source_job_id=raw.source_job_id,
            source_url=raw.source_url,
            canonical_url=canonical,
            title=raw.title,
            company=raw.company,
            location=raw.location,
            workplace_type=raw.workplace_type,
            salary_info=json.dumps(raw.salary_raw) if raw.salary_raw else None,
            employment_type=raw.employment_type,
            description_raw=raw.description_raw,
            description_clean=clean_desc,
            application_type=app_type,
            ats_provider=ats_provider,
            application_url=canonical,
            date_posted=raw.date_posted,
            status=job_status,
            match_reasons=[reject_reason] if reject_reason else [],
            job_metadata={
                **raw.metadata,
                "semantic_fingerprint": sem_fp,
            },
        )
        pending.add(url_fp)
        db.add(job_entry)

    db.commit()

    sweep_result = {
        "sweepId": sweep_id,
        "visited": visited,
        "new_jobs": new_jobs_count,
        "duplicate": duplicate_count,
        "filtered": filtered_count,
    }

    # Emit telemetry event
    await hub.broadcast("SWEEP_COMPLETED", sweep_result)
    logger.info("Sweep %s complete: %s", sweep_id, sweep_result)
    return sweep_result
