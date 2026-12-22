"""Advanced matching integration tests (Rust discovery -> worker scorer)."""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.api.routes import profile as profile_routes
from app.db import SessionLocal
from app.errors import AppException
from app.main import app
from app.matcher.service import (
    invalidate_worker_scores,
    process_score_queue,
    score_job,
)
from app.models.candidate import CandidateProfile, Skill
from app.models.job import Job
from app.models.settings import AppSetting
from app.scheduler import crawl_loop
from app.system_settings import DEFAULT_SETTINGS, save_settings

GOOD_JD = (
    "Senior Backend Engineer. 3+ years of experience. Must have Python, FastAPI, "
    "PostgreSQL, Docker, AWS. Visa sponsorship available."
)
LOW_SCORE_JD = (
    "Need an engineer with Rust, Java, Kotlin, C++, C#, .NET, TypeScript, "
    "JavaScript, React, Node.js, Vue, Next.js."
)
HARD_GATE_JD = (
    "Principal Engineer with 20+ years of experience. Must know Python and FastAPI."
)


def _create_profile(db) -> CandidateProfile:
    profile = CandidateProfile(
        id=str(uuid.uuid4()),
        full_name="Test Candidate",
        email=f"candidate-{uuid.uuid4()}@example.com",
        phone="+1 555-0100",
        city="New York",
        state="NY",
        country="US",
        citizenship=["US"],
        work_authorization="US Citizen",
        requires_sponsorship=False,
        requires_future_sponsorship=False,
        notice_period_weeks=2,
        willing_to_relocate=True,
        summary_baseline="Backend engineer.",
        target_preferences={},
    )
    db.add(profile)
    db.flush()
    for name, years in (
        ("Python", 5.0),
        ("FastAPI", 4.0),
        ("PostgreSQL", 4.0),
        ("Docker", 3.0),
        ("AWS", 3.0),
    ):
        db.add(
            Skill(
                id=str(uuid.uuid4()),
                candidate_id=profile.id,
                canonical_name=name,
                category="technical",
                proficiency="expert",
                years_of_experience=years,
                last_used_year=2026,
                aliases=[],
            )
        )
    db.commit()
    db.refresh(profile)
    return profile


@pytest.fixture
def candidate_profile(db_session):
    profile = _create_profile(db_session)
    try:
        yield profile
    finally:
        db_session.rollback()
        db_session.query(Skill).filter(Skill.candidate_id == profile.id).delete(
            synchronize_session=False
        )
        db_session.query(CandidateProfile).filter(
            CandidateProfile.id == profile.id
        ).delete(synchronize_session=False)
        db_session.commit()


@pytest.fixture
def job_factory(db_session):
    created: list[str] = []

    def make(
        *,
        status: str = "discovered",
        description: str = GOOD_JD,
        metadata: dict | None = None,
        match_score: float | None = None,
    ) -> Job:
        token = uuid.uuid4()
        url = f"https://boards.greenhouse.io/testco/jobs/{token}"
        job = Job(
            id=str(token),
            fingerprint=str(token),
            source="greenhouse",
            source_url=url,
            canonical_url=url,
            title="Senior Backend Engineer",
            company="TestCo",
            location="Remote",
            description_clean=description,
            application_type="ats_direct",
            ats_provider="GREENHOUSE",
            application_url=url,
            status=status,
            match_score=match_score,
            job_metadata=dict(metadata or {}),
        )
        db_session.add(job)
        db_session.commit()
        db_session.refresh(job)
        created.append(job.id)
        return job

    yield make
    db_session.rollback()
    if created:
        db_session.query(Job).filter(Job.id.in_(created)).delete(
            synchronize_session=False
        )
        db_session.commit()


def _save_native_schedule(db, enabled: bool):
    row = db.query(AppSetting).filter(AppSetting.key == "system_settings").first()
    old_value = row.value if row else None
    data = dict(DEFAULT_SETTINGS)
    data["native_schedule"] = enabled
    data["crawl_interval_minutes"] = 5
    data["crawl_max_companies_per_day"] = 10
    save_settings(db, data)
    return old_value


def _restore_system_settings(db, old_value) -> None:
    db.rollback()
    row = db.query(AppSetting).filter(AppSetting.key == "system_settings").first()
    if old_value is None:
        if row:
            db.delete(row)
    elif row:
        row.value = old_value
    else:
        db.add(AppSetting(key="system_settings", value=old_value))
    db.commit()


@pytest.mark.asyncio
async def test_rust_discovered_job_is_scored_and_marked_worker_scored(
    db_session, candidate_profile, job_factory
):
    job = job_factory(
        status="discovered",
        metadata={"filter_reason": None},
    )

    processed = await process_score_queue(db_session, batch_size=10)
    assert processed == 1

    db_session.refresh(job)
    assert job.status == "scored"
    assert job.match_score is not None and job.match_score >= 65.0
    assert "Python" in (job.skills_required or [])
    assert any("score=" in r for r in job.match_reasons)
    assert any("matched_skills=" in r for r in job.match_reasons)
    assert any("hard_gate=passed" in r for r in job.match_reasons)

    meta = job.job_metadata
    assert meta["filter_reason"] is None  # preserved from Rust discovery
    assert meta["worker_scored"] is True
    assert meta["score_source"] == "worker"
    assert set(meta["score_components"]) >= {"s_req", "s_pref", "s_vec", "s_llm", "s_exp"}
    assert meta["hard_gate"]["passed"] is True
    assert isinstance(meta["matched_skills"], list)
    assert isinstance(meta["missing_skills"], list)
    assert meta["parsed"]["required_hard_skills"]
    parsed_ts = datetime.fromisoformat(meta["scored_at"])
    assert parsed_ts.tzinfo is not None


@pytest.mark.asyncio
async def test_second_queue_run_does_not_rescore_worker_scored_job(
    db_session, candidate_profile, job_factory, monkeypatch
):
    job = job_factory(status="scored", metadata={"filter_reason": None}, match_score=42.0)
    assert await process_score_queue(db_session, batch_size=10) == 1
    db_session.refresh(job)
    first_scored_at = job.job_metadata["scored_at"]
    first_score = job.match_score

    async def _should_not_extract(_description):
        raise AssertionError("worker_scored job was re-scored")

    monkeypatch.setattr(
        "app.matcher.service.extract_job_profile", _should_not_extract
    )
    assert await process_score_queue(db_session, batch_size=10) == 0

    db_session.refresh(job)
    assert job.job_metadata["scored_at"] == first_scored_at
    assert job.match_score == first_score


@pytest.mark.asyncio
async def test_low_score_and_hard_gate_jobs_are_skipped(
    db_session, candidate_profile, job_factory
):
    low = job_factory(status="discovered", description=LOW_SCORE_JD)
    gated = job_factory(status="discovered", description=HARD_GATE_JD)

    processed = await process_score_queue(db_session, batch_size=10)
    assert processed == 2

    db_session.refresh(low)
    assert low.status == "skipped"
    assert low.match_score is not None and low.match_score < 65.0
    assert any("score_below_threshold" in r for r in low.match_reasons)
    assert any("missing_skills=" in r for r in low.match_reasons)

    db_session.refresh(gated)
    assert gated.status == "skipped"
    assert gated.match_score == 0.0
    assert any("hard_gate=failed" in r for r in gated.match_reasons)
    assert any("seniority_gap" in r for r in gated.match_reasons)
    assert gated.job_metadata["hard_gate"]["passed"] is False


@pytest.mark.asyncio
async def test_protected_status_preserved_while_score_updated(
    db_session, candidate_profile, job_factory
):
    job = job_factory(
        status="ready_to_apply",
        metadata={"worker_scored": True, "score_source": "worker"},
        match_score=10.0,
    )

    result = await score_job(db_session, job, force=True)
    assert result["status"] == "ready_to_apply"

    db_session.refresh(job)
    assert job.status == "ready_to_apply"
    assert job.match_score is not None and job.match_score >= 65.0
    assert job.job_metadata["worker_scored"] is True
    assert job.job_metadata["score_source"] == "worker"


@pytest.mark.asyncio
async def test_manual_score_endpoint_rescores_existing_worker_score(
    db_session, candidate_profile, job_factory
):
    job = job_factory(
        status="scored",
        metadata={"worker_scored": True, "score_source": "worker"},
        match_score=12.0,
    )

    client = TestClient(app)
    response = client.post(f"/api/v1/matcher/score/{job.id}")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["job_id"] == job.id
    assert body["status"] == "scored"
    assert body["match_score"] is not None and body["match_score"] >= 65.0
    assert body["hard_gate"]["passed"] is True
    assert set(body["components"]) >= {"s_req", "s_pref", "s_vec", "s_llm", "s_exp"}
    assert any("score=" in r for r in body["match_reasons"])

    db_session.expire_all()
    refreshed = db_session.query(Job).filter(Job.id == job.id).one()
    assert refreshed.match_score == body["match_score"]
    assert refreshed.job_metadata["worker_scored"] is True

    missing = client.post(f"/api/v1/matcher/score/{uuid.uuid4()}")
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "job_not_found"


@pytest.mark.asyncio
async def test_no_candidate_profile_returns_zero_and_leaves_job_untouched(
    db_session, job_factory, monkeypatch
):
    job = job_factory(status="score_queued", metadata={}, match_score=None)

    def _missing_profile(_db):
        raise AppException(
            code="not_found",
            message="No candidate profile configured yet",
            status_code=404,
        )

    monkeypatch.setattr(profile_routes, "get_profile", _missing_profile)

    assert await process_score_queue(db_session, batch_size=10) == 0

    db_session.refresh(job)
    assert job.status == "score_queued"
    assert job.match_score is None
    assert job.job_metadata.get("worker_scored") is not True

    client = TestClient(app)
    response = client.post(f"/api/v1/matcher/score/{job.id}")
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"


def test_invalidate_worker_scores_requeues_unprotected_jobs(
    db_session, job_factory
):
    requeue_statuses = ("discovered", "scored", "skipped", "score_queued")
    protected_statuses = (
        "ready_to_apply",
        "applied",
        "applying",
        "tailoring",
        "archived",
    )
    requeued = [
        job_factory(
            status=status,
            metadata={"worker_scored": True, "score_source": "worker"},
        )
        for status in requeue_statuses
    ]
    protected = [
        job_factory(
            status=status,
            metadata={"worker_scored": True, "score_source": "worker"},
            match_score=80.0,
        )
        for status in protected_statuses
    ]

    expected = (
        db_session.query(Job)
        .filter(Job.status.in_(requeue_statuses))
        .count()
    )
    assert invalidate_worker_scores(db_session) == expected

    db_session.expire_all()
    for job in requeued:
        refreshed = db_session.query(Job).filter(Job.id == job.id).one()
        assert refreshed.status == "score_queued"
        assert refreshed.job_metadata["worker_scored"] is False
        assert refreshed.job_metadata["needs_rescore"] is True

    for job in protected:
        refreshed = db_session.query(Job).filter(Job.id == job.id).one()
        assert refreshed.status in protected_statuses
        assert refreshed.job_metadata["worker_scored"] is True
        assert refreshed.job_metadata.get("needs_rescore") is not True


@pytest.mark.asyncio
async def test_profile_save_invalidates_worker_scores_via_route(
    db_session, candidate_profile, job_factory
):
    from app.schemas.profile import CandidateProfileIn, SkillIn

    job = job_factory(
        status="scored",
        metadata={"worker_scored": True, "score_source": "worker"},
        match_score=88.0,
    )

    payload = CandidateProfileIn(
        full_name="Updated Candidate",
        email=candidate_profile.email,
        phone="+1 555-0100",
        city="New York",
        state="NY",
        country="US",
        work_authorization="US Citizen",
        summary_baseline="Updated.",
        skills=[SkillIn(canonical_name="Python", years_of_experience=6.0)],
    )
    profile_routes.upsert_profile(payload, db=db_session)

    db_session.expire_all()
    refreshed = db_session.query(Job).filter(Job.id == job.id).one()
    assert refreshed.status == "score_queued"
    assert refreshed.job_metadata["worker_scored"] is False
    assert refreshed.job_metadata["needs_rescore"] is True


@pytest.mark.asyncio
async def test_crawl_loop_skips_when_native_schedule_enabled(
    db_session, monkeypatch
):
    old_value = _save_native_schedule(db_session, True)

    sweep_calls: list[int | None] = []

    async def fake_sweep(db, company_limit=None):
        sweep_calls.append(company_limit)
        return {"sweepId": "test", "new_jobs": 0, "filtered": 0}

    monkeypatch.setattr("app.crawler.service.run_crawler_sweep", fake_sweep)

    sleeps: list[float] = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)
        raise asyncio.CancelledError

    monkeypatch.setattr(
        "app.scheduler.asyncio",
        SimpleNamespace(sleep=fake_sleep, CancelledError=asyncio.CancelledError),
    )

    try:
        await crawl_loop(SessionLocal)
    finally:
        _restore_system_settings(db_session, old_value)

    assert sweep_calls == []
    assert sleeps == [5 * 60]


@pytest.mark.asyncio
async def test_crawl_loop_runs_sweep_when_native_schedule_disabled(
    db_session, monkeypatch
):
    old_value = _save_native_schedule(db_session, False)

    sweep_calls: list[int | None] = []

    async def fake_sweep(db, company_limit=None):
        sweep_calls.append(company_limit)
        return {"sweepId": "test", "new_jobs": 0, "filtered": 0}

    monkeypatch.setattr("app.crawler.service.run_crawler_sweep", fake_sweep)

    sleeps: list[float] = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)
        raise asyncio.CancelledError

    monkeypatch.setattr(
        "app.scheduler.asyncio",
        SimpleNamespace(sleep=fake_sleep, CancelledError=asyncio.CancelledError),
    )

    try:
        await crawl_loop(SessionLocal)
    finally:
        _restore_system_settings(db_session, old_value)

    assert len(sweep_calls) == 1
    assert sleeps == [5 * 60]
