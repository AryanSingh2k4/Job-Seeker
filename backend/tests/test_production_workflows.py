"""Production workflow tests: real confirmation, cancellation, assisted-only."""

from __future__ import annotations

import asyncio
import uuid
from pathlib import Path
from typing import Any

import pytest
from playwright.async_api import async_playwright
from starlette.background import BackgroundTasks

from app.api.routes.applications import (
    abort_application,
    start_application,
)
from app.api.routes.applications import (
    approve_application as approve_route,
)
from app.applier import engine as engine_module
from app.applier.adapters.base import ApplicationSubmissionResult
from app.applier.confirmation import capture_submission_evidence, wait_for_confirmation
from app.applier.engine import ApplicationEngine
from app.config import get_settings
from app.errors import AppException
from app.models.application import Application, QAAnswerAudit
from app.models.candidate import CandidateProfile
from app.models.job import Job
from app.models.settings import AppSetting
from app.system_settings import DEFAULT_SETTINGS, save_settings


def _clear_settings(db) -> None:
    db.query(AppSetting).filter(AppSetting.key == "system_settings").delete()
    db.commit()


@pytest.fixture
def workflow_context(db_session):
    _clear_settings(db_session)
    profile = CandidateProfile(
        id=str(uuid.uuid4()),
        full_name="Workflow Tester",
        email=f"workflow-{uuid.uuid4()}@example.com",
        phone="+1 555-0199",
        city="Austin",
        state="TX",
        country="US",
        citizenship=["US"],
        work_authorization="US Citizen",
        requires_sponsorship=False,
        requires_future_sponsorship=False,
        notice_period_weeks=2,
        willing_to_relocate=True,
        summary_baseline="Test engineer.",
        target_preferences={},
    )
    db_session.add(profile)
    settings = dict(DEFAULT_SETTINGS)
    settings["daily_caps"] = {"linkedin": 50, "ats": 50, "global": 100}
    settings["company_cooldown_days"] = 1
    save_settings(db_session, settings)
    db_session.commit()
    created_jobs: list[str] = []
    created_apps: list[str] = []

    def make_job(status: str = "ready_to_apply", url: str | None = None) -> Job:
        token = uuid.uuid4()
        job_url = url or f"https://boards.greenhouse.io/testco/jobs/{token}"
        job = Job(
            id=str(token),
            fingerprint=str(token),
            source="greenhouse",
            source_url=job_url,
            canonical_url=job_url,
            title="Backend Engineer",
            company=f"Co-{token}",
            location="Remote",
            description_clean="Build services with Python and Rust.",
            application_type="ats_direct",
            ats_provider="GREENHOUSE",
            application_url=job_url,
            status=status,
        )
        db_session.add(job)
        db_session.flush()
        created_jobs.append(job.id)
        return job

    def make_app(job: Job, *, status: str = "QUEUED", mode: str = "ASSISTED_REVIEW") -> Application:
        app = Application(
            id=str(uuid.uuid4()),
            job_id=job.id,
            platform="GREENHOUSE",
            submission_mode=mode,
            status=status,
        )
        db_session.add(app)
        db_session.flush()
        created_apps.append(app.id)
        return app

    try:
        yield db_session, profile, make_job, make_app
    finally:
        db_session.rollback()
        if created_apps:
            db_session.query(QAAnswerAudit).filter(
                QAAnswerAudit.application_id.in_(created_apps)
            ).delete(synchronize_session=False)
            db_session.query(Application).filter(Application.id.in_(created_apps)).delete(
                synchronize_session=False
            )
        if created_jobs:
            db_session.query(Job).filter(Job.id.in_(created_jobs)).delete(
                synchronize_session=False
            )
        db_session.query(CandidateProfile).filter(CandidateProfile.id == profile.id).delete(
            synchronize_session=False
        )
        _clear_settings(db_session)
        db_session.commit()


class _EmptyLocator:
    async def count(self) -> int:
        return 0


class _FakePage:
    def __init__(self) -> None:
        self.closed = False
        self.url = "https://boards.greenhouse.io/testco/jobs/1"

    async def goto(self, *_args, **_kwargs) -> None:
        return None

    async def content(self) -> str:
        return "<html><body></body></html>"

    async def close(self) -> None:
        self.closed = True

    def locator(self, _selector: str) -> _EmptyLocator:
        return _EmptyLocator()


class _FakeBrowserManager:
    def __init__(self) -> None:
        self.page = _FakePage()
        self.closed = False

    async def new_page(self) -> _FakePage:
        return self.page

    async def close(self) -> None:
        self.closed = True


def _patch_engine(monkeypatch, adapter):
    manager = _FakeBrowserManager()
    monkeypatch.setattr(engine_module, "get_browser_manager", lambda: manager)
    monkeypatch.setattr(engine_module, "get_adapter_for_url", lambda *_args: adapter)
    monkeypatch.setenv("AUTOJOB_TEST_MODE", "1")
    return manager


@pytest.mark.asyncio
async def test_confirmation_helper_requires_real_page_evidence(monkeypatch, tmp_path):
    monkeypatch.setenv("AUTOJOB_DATA_DIR", str(tmp_path))
    get_settings.cache_clear()
    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            page = await browser.new_page()

            await page.set_content(
                "<main><h1>Application received</h1>"
                "<p>Confirmation <strong data-test='receipt'>REAL-ATS-2026-0042</strong></p></main>"
            )
            evidence = await wait_for_confirmation(page, "MOCK_ATS", timeout_ms=500)
            assert evidence.confirmed is True
            assert evidence.receipt == "REAL-ATS-2026-0042"

            await page.set_content("<main><h1>Job application form</h1><button>Submit</button></main>")
            missing = await wait_for_confirmation(page, "GREENHOUSE", timeout_ms=300)
            assert missing.confirmed is False
            assert missing.receipt is None

            await page.set_content("<main><h1>Thanks for applying!</h1><p>We received your application.</p></main>")
            captured = await capture_submission_evidence(page, "GREENHOUSE", "test_confirm", timeout_ms=500)
            assert captured.confirmed is True
            assert captured.receipt
            assert captured.screenshot_path and Path(captured.screenshot_path).is_file()
            await browser.close()
    finally:
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_engine_cancellation_closes_page_and_keeps_browser(workflow_context, monkeypatch):
    db, _profile, make_job, make_app = workflow_context
    job = make_job()
    app = make_app(job)
    db.commit()
    started = asyncio.Event()

    class HangingAdapter:
        platform_name = "GREENHOUSE"

        async def fill_and_submit(self, **kwargs: Any) -> ApplicationSubmissionResult:
            started.set()
            event = kwargs.get("approval_event")
            assert event is not None
            await event.wait()
            raise AssertionError("cancelled review should not resume")

    manager = _patch_engine(monkeypatch, HangingAdapter())
    engine = ApplicationEngine(db=db)
    task = asyncio.create_task(engine.execute_application(app.id))
    await asyncio.wait_for(started.wait(), timeout=3)

    response = await abort_application(app.id, db=db)
    assert response.status == "CANCELLED"
    result = await asyncio.wait_for(task, timeout=5)

    assert result.status == "CANCELLED"
    assert manager.page.closed is True
    assert manager.closed is False
    db.refresh(app)
    db.refresh(job)
    assert app.status == "CANCELLED"
    assert app.confirmation_receipt is None
    assert job.status == "ready_to_apply"


@pytest.mark.asyncio
async def test_engine_approval_only_marks_submitted_with_receipt(workflow_context, monkeypatch):
    db, _profile, make_job, make_app = workflow_context
    job = make_job()
    app = make_app(job)
    db.commit()
    started = asyncio.Event()

    class ApprovalAdapter:
        platform_name = "GREENHOUSE"

        async def fill_and_submit(self, **kwargs: Any) -> ApplicationSubmissionResult:
            started.set()
            event = kwargs.get("approval_event")
            assert event is not None
            await event.wait()
            return ApplicationSubmissionResult(
                status="SUBMITTED",
                confirmation_receipt="ATS-REAL-9988",
                qa_audit_records=[{
                    "question_text": "Authorized?",
                    "answer_value": "Yes",
                    "resolution_tier": "DETERMINISTIC",
                    "confidence_score": 1.0,
                }],
            )

    _patch_engine(monkeypatch, ApprovalAdapter())
    engine = ApplicationEngine(db=db)
    task = asyncio.create_task(engine.execute_application(app.id))
    await asyncio.wait_for(started.wait(), timeout=3)

    # No review DOM selector is present. The adapter itself signals readiness.
    db.refresh(app)
    assert app.status == "PAUSED_FOR_REVIEW"
    response = await approve_route(app.id, db=db)
    assert response.status == "RESUMING"
    result = await asyncio.wait_for(task, timeout=5)

    assert result.status == "SUBMITTED"
    assert result.confirmation_receipt == "ATS-REAL-9988"
    db.refresh(app)
    db.refresh(job)
    assert app.status == "SUBMITTED"
    assert app.confirmation_receipt == "ATS-REAL-9988"
    assert job.status == "applied"


@pytest.mark.asyncio
async def test_engine_downgrades_submitted_without_receipt(workflow_context, monkeypatch):
    db, _profile, make_job, make_app = workflow_context
    job = make_job()
    app = make_app(job)
    db.commit()

    class FakeReceiptAdapter:
        platform_name = "GREENHOUSE"

        async def fill_and_submit(self, **_kwargs: Any) -> ApplicationSubmissionResult:
            return ApplicationSubmissionResult(status="SUBMITTED", confirmation_receipt=None)

    _patch_engine(monkeypatch, FakeReceiptAdapter())
    engine = ApplicationEngine(db=db)
    result = await engine.execute_application(app.id)

    assert result.status == "PAUSED_FOR_REVIEW"
    assert result.confirmation_receipt is None
    db.refresh(app)
    db.refresh(job)
    assert app.status == "PAUSED_FOR_REVIEW"
    assert app.confirmation_receipt is None
    assert job.status == "applying"


@pytest.mark.asyncio
async def test_autonomous_submission_is_forced_to_assisted(workflow_context, monkeypatch):
    db, _profile, make_job, make_app = workflow_context
    job = make_job()
    app = make_app(job, mode="AUTONOMOUS")
    db.commit()
    seen: dict[str, Any] = {}

    class RecordingAdapter:
        platform_name = "GREENHOUSE"

        async def fill_and_submit(self, **kwargs: Any) -> ApplicationSubmissionResult:
            seen.update(kwargs)
            return ApplicationSubmissionResult(
                status="SUBMITTED",
                confirmation_receipt="REAL-OK-123",
            )

    _patch_engine(monkeypatch, RecordingAdapter())
    engine = ApplicationEngine(db=db)
    result = await engine.execute_application(app.id)

    assert result.status == "SUBMITTED"
    assert seen["submission_mode"] == "ASSISTED_REVIEW"
    db.refresh(app)
    assert app.submission_mode == "ASSISTED_REVIEW"


@pytest.mark.asyncio
async def test_abort_queued_application_marks_cancelled(workflow_context):
    db, _profile, make_job, make_app = workflow_context
    job = make_job()
    app = make_app(job, status="QUEUED")
    db.commit()

    response = await abort_application(app.id, db=db)
    assert response.status == "CANCELLED"
    db.refresh(app)
    db.refresh(job)
    assert app.status == "CANCELLED"
    assert job.status == "ready_to_apply"

    with pytest.raises(AppException) as exc:
        await abort_application(app.id, db=db)
    assert exc.value.code == "INVALID_STATE"


def test_start_application_forces_assisted_mode(workflow_context):
    db, _profile, make_job, _make_app = workflow_context
    job = make_job()
    db.commit()
    response = start_application(job.id, BackgroundTasks(), db=db)
    try:
        app = db.query(Application).filter(Application.id == response.application_id).one()
        assert app.submission_mode == "ASSISTED_REVIEW"
    finally:
        db.query(Application).filter(Application.id == response.application_id).delete(
            synchronize_session=False
        )
        db.commit()
