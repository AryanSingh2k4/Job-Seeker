"""Cross-check desktop/worker data using real SQLite rows and offline fixtures."""

from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path

import pytest
from fastapi import BackgroundTasks, UploadFile
from pypdf import PdfReader
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.api.routes import applications, jobs, matcher, profile
from app.applier.adapters import get_adapter_for_url
from app.applier.qa import QAResolver, ScreeningQuestion
from app.crawler import registry, service
from app.crawler.models import RawJobPosting
from app.crawler.sources import jobspy_worker
from app.db import Base
from app.errors import AppException
from app.matcher.service import invalidate_worker_scores, score_job
from app.models.application import Application
from app.models.job import Job, TailoredResume
from app.schemas.job import (
    JobActionRequest,
    JobCrawlRequest,
    JobSourceCreate,
    ParsedJobProfile,
)
from app.schemas.profile import CandidateProfileIn, ResumeImportConfirmIn
from app.system_settings import save_settings


@pytest.fixture
def db():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine, autoflush=False) as session:
        yield session
    engine.dispose()


@pytest.fixture
def job(db):
    url = "https://jobs.lever.co/company/1"
    row = Job(
        fingerprint="j1",
        source="lever",
        source_url=url,
        canonical_url=url,
        title="Analyst",
        company="Example",
        location="Remote",
        description_clean="SQL",
        application_type="ats_direct",
        ats_provider="lever",
        application_url=url,
        status="ready_to_apply",
    )
    db.add(row)
    db.commit()
    return row


CONTACT = dict(
    full_name="Lee Doe",
    email="lee@example.org",
    phone="+1 555 010 1111",
    city="Toronto",
    state="ON",
    country="Canada",
    work_authorization="Permit",
)


def test_calendar_rollover(monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return cls(2028, 2, 29, 23, 30, tzinfo=tz)

    monkeypatch.setattr(jobspy_worker, "datetime", Clock)
    monkeypatch.setattr(jobspy_worker, "_ERROR_COUNT", 2)
    monkeypatch.setattr(jobspy_worker, "_CIRCUIT_OPEN_UNTIL", None)
    jobspy_worker.JobSpyWorker.record_failure()
    assert jobspy_worker._CIRCUIT_OPEN_UNTIL == datetime(
        2028, 3, 1, 23, 30, tzinfo=timezone.utc
    )


@pytest.mark.asyncio
async def test_board_tokens_disabled_sources_duplicates_and_cap(db, monkeypatch):
    monkeypatch.setattr(
        registry,
        "load_registry_seed",
        lambda: [
            dict(company="Disabled", providers=["lever"], lever="skip"),
            dict(company="Other", providers=["ashby"], ashby="other"),
        ],
    )
    jobs.delete_source("disabled", db)
    jobs.add_source(JobSourceCreate(company="CaseTest", lever="my-Token"), db)
    jobs.add_source(JobSourceCreate(company="casetest", ashby="another"), db)
    assert len(jobs.list_sources(db)) == 3
    assert [r["company"] for r in registry.get_active_companies(db)] == [
        "Other",
        "CaseTest",
    ]
    save_settings(db, {"crawl_max_companies_per_day": 1})
    calls = []

    async def fetch(token, company, client):
        calls.append((token, company))
        url = "https://jobs.lever.co/my-Token/1"
        row = RawJobPosting("lever", "1", url, "Analyst", company, "Remote", "SQL", url)
        return [row, row]

    monkeypatch.setattr(service, "fetch_lever_jobs", fetch)
    tasks = BackgroundTasks()
    response = jobs.trigger_crawl(tasks, JobCrawlRequest(sources=["lever"]), db)
    await tasks()
    assert tasks.tasks[0].kwargs["sweep_id"] == response.sweep_id
    assert calls == [("my-Token", "CaseTest")]
    assert db.query(Job).count() == 1
    with pytest.raises(AppException) as exc:
        jobs.trigger_crawl(BackgroundTasks(), None, db)
    assert exc.value.status_code == 409
    assert (await service.run_crawler_sweep(db))["visited"] == 0


@pytest.mark.asyncio
async def test_import_review_and_replay(db):
    file = UploadFile(
        BytesIO(b"Lee Doe\nlee@example.org\n+1 555 010 1111\nC++ C# .NET SQL"),
        filename="lee.txt",
    )
    result = await profile.import_resume(file, db)
    skills = {s["canonical_name"]: s["id"] for s in result.draft["skills"]}
    assert set(skills) == {"C++", "C#", ".NET", "SQL"}
    confirm = ResumeImportConfirmIn(
        draft_id=result.draft_id, accepted={"skill_ids": [skills["C#"]]}
    )
    with pytest.raises(AppException) as exc:
        profile.confirm_import_resume(confirm, db)
    assert "work_authorization" in exc.value.details["missing"]
    confirm.edits = {
        k: CONTACT[k] for k in ("work_authorization", "city", "state", "country")
    }
    saved = profile.confirm_import_resume(confirm, db)
    assert saved.email == CONTACT["email"] and saved.full_name == "Lee Doe"
    assert saved.citizenship == [] and not saved.work_experiences
    assert [s.canonical_name for s in saved.skills] == ["C#"]
    with pytest.raises(AppException) as exc:
        profile.confirm_import_resume(confirm, db)
    assert exc.value.status_code == 409
    with pytest.raises(AppException):
        await profile.import_resume(UploadFile(BytesIO(b"\x00\x01")), db)


@pytest.mark.asyncio
async def test_profile_and_real_documents(db, job, monkeypatch, tmp_path):
    monkeypatch.setattr(matcher.get_settings(), "output_dir", tmp_path)

    async def parsed(_text):
        return ParsedJobProfile(required_hard_skills=["SQL"])

    monkeypatch.setattr(matcher, "extract_job_profile", parsed)
    with pytest.raises(AppException) as exc:
        matcher.get_tailored_resume(job.id, db)
    assert exc.value.status_code == 404
    payload = CandidateProfileIn(
        **CONTACT,
        projects=[
            dict(
                name="Analysis",
                description="Developer",
                url="https://example.org",
                live_url="https://example.org/live",
                bullets=[
                    dict(raw_text="Improved SQL reporting by 20%.", verified=True),
                    dict(raw_text="Unverified claim."),
                ],
            )
        ],
        certifications=[
            dict(
                name="Writing",
                issuing_organization="Example",
                issue_date="2025",
                credential_url="https://example.org/cert",
            )
        ],
    )
    saved = profile.upsert_profile(payload, db)
    assert saved.projects[0].description == "Developer"
    assert saved.projects[0].live_url.endswith("/live")
    assert saved.certifications[0].credential_url.endswith("/cert")
    assert saved.first_name == "Lee" and saved.last_name == "Doe"
    result = await matcher.tailor_for_job(job.id, db)
    assert result.selected_bullet_ids == [saved.projects[0].bullets[0].id]
    assert result.cover_letter_pdf_url.endswith("?format=pdf")
    for response in (
        matcher.get_tailored_resume(job.id, db),
        matcher.get_cover_letter(job.id, "pdf", db),
    ):
        text = " ".join(PdfReader(response.path).pages[0].extract_text().split())
        assert "Improved SQL reporting by 20%." in text
        assert "Unverified claim" not in text
    draft = await profile.import_resume(
        UploadFile(BytesIO(Path(response.path).read_bytes())), db
    )
    assert any(s["canonical_name"] == "SQL" for s in draft.draft["skills"])
    profile.upsert_profile(CandidateProfileIn(**CONTACT, projects=[]), db)
    assert not profile.get_profile(db).projects
    assert profile.get_profile(db).certifications
    await matcher.tailor_for_job(job.id, db)
    row = db.query(TailoredResume).one()
    assert (
        "SQL reporting" not in row.typst_source
        and "SQL reporting" not in row.cover_letter_text
    )


@pytest.mark.asyncio
async def test_skip_and_real_score_details(db, job, monkeypatch):
    profile.upsert_profile(
        CandidateProfileIn(**CONTACT, target_preferences={"resume_keywords": ["SQL"]}),
        db,
    )
    job.status = "scored"
    job.match_score = 20
    db.commit()
    assert jobs.get_job(job.id, db).score_breakdown is None

    async def parsed(_text):
        jobs.job_action(job.id, JobActionRequest(action="skip"), db)
        return ParsedJobProfile(required_hard_skills=["SQL", "Rust"])

    monkeypatch.setattr("app.matcher.service.extract_job_profile", parsed)
    await score_job(db, job)
    assert job.status == "skipped"
    assert invalidate_worker_scores(db) == 0
    detail = jobs.get_job(job.id, db)
    assert detail.score_breakdown.matched_skills == ["SQL"]
    assert detail.score_breakdown.missing_skills == ["Rust"]
    assert detail.score_breakdown.components.s_req == 0.5
    assert detail.score_breakdown.degraded


def test_no_duplicate_runs_or_post_submission_mutations(db, job):
    result = applications.start_application(job.id, BackgroundTasks(), db)
    app = db.get(Application, result.application_id)
    for state in ("QUEUED", "SUBMITTED"):
        app.status = state
        db.commit()
        with pytest.raises(AppException) as exc:
            applications.start_application(job.id, BackgroundTasks(), db)
        assert exc.value.status_code == 409
        with pytest.raises(AppException):
            jobs.job_action(job.id, JobActionRequest(action="archive"), db)
    assert db.query(Application).count() == 1
    with pytest.raises(ValueError):
        get_adapter_for_url("https://example.org/unknown")


@pytest.mark.asyncio
async def test_sensitive_answers_require_verified_facts(db, monkeypatch):
    saved = profile.upsert_profile(
        CandidateProfileIn(**CONTACT, requires_future_sponsorship=True), db
    )
    resolver = QAResolver(saved)

    async def never_guess(_question):
        pytest.fail("sensitive questions must not go to an LLM")

    monkeypatch.setattr(resolver, "_resolve_llm", never_guess)
    for text in (
        "Are you authorized to work in the US?",
        "Years of Rust experience",
        "I agree to the terms",
        "Do you have a security clearance?",
    ):
        answer = await resolver.resolve(ScreeningQuestion(text=text))
        assert answer.resolution_tier == "UNRESOLVED" and not answer.user_verified
    question = ScreeningQuestion(
        text="Will you now or in the future require sponsorship?"
    )
    assert (await resolver.resolve(question)).answer_value == "yes"
    question.options = ["No", "Not yes"]
    assert not (await resolver.resolve(question)).answer_value


def test_partial_settings_keep_limits_and_desktop_ownership(db, monkeypatch):
    from app.api.routes import health, settings
    from app.schemas.settings import SettingsUpdate

    save_settings(
        db,
        {
            "daily_caps": {"global": 0, "ats": 2},
            "working_hours": {"days": [6]},
            "llm": {"spend_this_month_usd": 8},
        },
    )
    result = settings.update_settings(
        SettingsUpdate.model_validate(
            {
                "daily_caps": {"linkedin": 3},
                "working_hours": {"end": "15:00"},
                "llm": {"spend_this_month_usd": 0, "monthly_budget_usd": 10},
                "native_schedule": True,
            }
        ),
        db,
    )
    assert result.daily_caps.global_ == 0 and result.daily_caps.ats == 2
    assert result.working_hours.days == [6]
    assert result.llm.spend_this_month_usd == 8
    monkeypatch.setattr(
        health,
        "scheduler_state",
        lambda: {"crawl": "running", "match": "idle", "apply": "idle"},
    )
    assert health.get_health(db).scheduler.crawl == "idle"


@pytest.mark.asyncio
async def test_browser_status_launch_manual_close_and_relaunch(monkeypatch, tmp_path):
    from app.api.routes import browser
    from app.applier.runtime import BrowserRuntimeManager
    from app.config import get_settings

    manager = BrowserRuntimeManager()
    monkeypatch.setattr(browser, "get_browser_manager", lambda: manager)
    monkeypatch.setattr(get_settings(), "browser_profile", tmp_path / "test-profile")
    monkeypatch.setenv("AUTOJOB_HEADLESS", "1")
    initial = await browser.get_browser_status()
    assert (
        not initial.running and Path(initial.profile_path) == tmp_path / "test-profile"
    )
    try:
        assert (await browser.launch_browser()).running
        context = await manager.get_or_launch_context()
        await context.close()
        assert not (await browser.get_browser_status()).running
        assert (await browser.launch_browser()).running
    finally:
        assert not (await browser.close_browser()).running


@pytest.mark.asyncio
async def test_board_payloads_tolerate_missing_fields_and_keep_requirements():
    import httpx

    from app.crawler.pipeline.sanitize import sanitize_job_description

    def respond(request):
        assert request.method == "GET"
        if "ashbyhq" in request.url.host:
            data = {
                "jobs": [
                    {"id": "1", "title": "Hidden", "isListed": False},
                    {
                        "id": "2",
                        "title": "Hybrid",
                        "location": "Toronto",
                        "workplaceType": "Hybrid",
                        "employmentType": None,
                    },
                ]
            }
        elif "greenhouse" in request.url.host:
            data = {
                "jobs": [
                    {"title": None},
                    {
                        "id": "3",
                        "title": "Analyst",
                        "offices": None,
                        "location": None,
                        "content": "&lt;b&gt;SQL&lt;/b&gt;",
                    },
                ]
            }
        else:
            data = [
                {
                    "text": "Developer",
                    "id": "4",
                    "categories": None,
                    "lists": None,
                    "descriptionPlain": "Rust",
                    "additionalPlain": "No visa sponsorship",
                }
            ]
        return httpx.Response(200, json=data)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        ashby = await service.fetch_ashby_jobs("company", "Company", client)
        assert [j.workplace_type for j in ashby] == ["hybrid"]
        greenhouse = await service.fetch_greenhouse_jobs("company", "Company", client)
        assert sanitize_job_description(greenhouse[0].description_raw) == "SQL"
        lever = await service.fetch_lever_jobs("company", "Company", client)
        assert lever[0].description_raw == "Rust\nNo visa sponsorship"
