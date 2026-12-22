"""Ashby ATS Platform Adapter."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any, Callable

from playwright.async_api import Page

from app.applier.adapters.base import ApplicationSubmissionResult, BaseAdapter
from app.applier.adapters.common import (
    click_first,
    fill_first,
    unconfirmed_result,
    upload_first,
)
from app.applier.confirmation import capture_screenshot, capture_submission_evidence
from app.applier.qa import QAResolver, ScreeningQuestion
from app.schemas.profile import CandidateProfileOut

logger = logging.getLogger(__name__)


class AshbyAdapter(BaseAdapter):
    """Adapter for Ashby job application pages."""

    platform_name = "ASHBY"

    def can_handle(self, url: str, html: str = "") -> bool:
        if "ashbyhq.com" in url.lower():
            return True
        if 'data-ashby="application"' in html or "ashby" in html.lower():
            return True
        return False

    async def fill_and_submit(
        self,
        page: Page,
        profile: CandidateProfileOut,
        resume_pdf_path: Path,
        cover_letter: str | None = None,
        submission_mode: str = "ASSISTED_REVIEW",
        approval_event: asyncio.Event | None = None,
        on_qa_answered: Callable[[dict[str, Any]], None] | None = None,
        fast_mode: bool = False,
    ) -> ApplicationSubmissionResult:
        qa_records: list[dict[str, Any]] = []
        resolver = QAResolver(profile)
        if submission_mode != "ASSISTED_REVIEW":
            logger.warning("Ashby: autonomous submission is disabled; forcing assisted review")
            submission_mode = "ASSISTED_REVIEW"

        try:
            logger.info("Ashby: Locating form fields")
            await page.wait_for_selector(
                "form, input[name='name'], input[name='email']",
                state="visible",
                timeout=15000,
            )

            await fill_first(
                page,
                ["input[name='name']", "input[autocomplete='name']"],
                profile.full_name,
                fast_mode=fast_mode,
            )
            await fill_first(
                page,
                ["input[name='email']", "input[autocomplete='email']", "input[type='email']"],
                profile.email,
                fast_mode=fast_mode,
            )
            await fill_first(
                page,
                ["input[name='phone']", "input[autocomplete='tel']", "input[type='tel']"],
                profile.phone,
                fast_mode=fast_mode,
            )
            if profile.linkedin_url:
                await fill_first(
                    page,
                    ["input[name*='linkedin' i]", "input[autocomplete*='linkedin' i]"],
                    profile.linkedin_url,
                    fast_mode=fast_mode,
                )

            await upload_first(
                page,
                ["input[type='file'][name*='resume' i]", "input[type='file']"],
                resume_pdf_path,
            )
            if cover_letter:
                await fill_first(
                    page,
                    ["textarea[name*='cover' i]", "textarea"],
                    cover_letter,
                    fast_mode=fast_mode,
                )

            # Fill visible custom text/textarea questions when a matching
            # label is available; unknown fields stay for human review.
            questions = page.locator("[data-field], .ashby-application-form-field-entry")
            count = await questions.count()
            for i in range(min(count, 30)):
                field = questions.nth(i)
                label = field.locator("label, legend").first
                if await label.count() == 0:
                    continue
                text = (await label.inner_text()).strip()
                if not text or any(
                    x in text.lower() for x in ("name", "email", "phone", "resume", "linkedin")
                ):
                    continue
                res = await resolver.resolve(ScreeningQuestion(text=text))
                qa_records.append({
                    "question_text": text,
                    "answer_value": res.answer_value,
                    "resolution_tier": res.resolution_tier,
                    "confidence_score": res.confidence_score,
                    "user_verified": res.user_verified,
                })
                if on_qa_answered:
                    on_qa_answered(qa_records[-1])
                if not res.answer_value:
                    continue
                if await field.locator("select").count() > 0:
                    try:
                        await field.locator("select").first.select_option(label=res.answer_value)
                    except Exception:
                        pass
                elif await field.locator("input[type='text'], textarea").count() > 0:
                    try:
                        await field.locator("input[type='text'], textarea").first.fill(res.answer_value)
                    except Exception:
                        pass

            if submission_mode == "ASSISTED_REVIEW" and approval_event is not None:
                logger.info("Ashby: Pausing for review approval...")
                await approval_event.wait()

            clicked = await click_first(
                page,
                [
                    "button[type='submit']",
                    "button:has-text('Submit Application')",
                    "button:has-text('Submit')",
                ],
                timeout_ms=15000,
            )
            if not clicked:
                screenshot = await capture_screenshot(page, "ashby_failure")
                return ApplicationSubmissionResult(
                    status="FAILED",
                    failure_stage="FINAL_SUBMIT",
                    failure_reason="Ashby submit button was not found.",
                    screenshot_path=screenshot,
                    qa_audit_records=qa_records,
                )

            evidence = await capture_submission_evidence(page, "ASHBY", "ashby_submission")
            if not evidence.confirmed or not evidence.receipt:
                return unconfirmed_result("Ashby", evidence, qa_records)

            return ApplicationSubmissionResult(
                status="SUBMITTED",
                confirmation_receipt=evidence.receipt,
                screenshot_path=evidence.screenshot_path,
                qa_audit_records=qa_records,
            )

        except Exception as e:
            logger.error("Ashby submission failed: %s", e)
            screenshot = await capture_screenshot(page, "ashby_failure")
            return ApplicationSubmissionResult(
                status="FAILED",
                failure_stage="FINAL_SUBMIT",
                failure_reason=str(e),
                screenshot_path=screenshot,
                qa_audit_records=qa_records,
            )
