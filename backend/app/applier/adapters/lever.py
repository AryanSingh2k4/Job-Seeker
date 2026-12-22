"""Lever ATS Platform Adapter."""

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
from app.applier.humanize import human_type
from app.applier.qa import QAResolver, ScreeningQuestion
from app.schemas.profile import CandidateProfileOut

logger = logging.getLogger(__name__)


class LeverAdapter(BaseAdapter):
    """Adapter for Lever ATS job applications."""

    platform_name = "LEVER"

    def can_handle(self, url: str, html: str = "") -> bool:
        if "lever.co" in url.lower():
            return True
        if 'id="application-form"' in html:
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
            logger.warning("Lever: autonomous submission is disabled; forcing assisted review")
            submission_mode = "ASSISTED_REVIEW"

        try:
            logger.info("Lever: Locating form fields")
            await page.wait_for_selector(
                "#application-form, form[action*='lever'], input[name='name'], input[name='email']",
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
                ["input[name='email']", "input[type='email']"],
                profile.email,
                fast_mode=fast_mode,
            )
            await fill_first(
                page,
                ["input[name='phone']", "input[type='tel']"],
                profile.phone,
                fast_mode=fast_mode,
            )
            if profile.linkedin_url:
                await fill_first(
                    page,
                    ["input[name='urls[LinkedIn]']", "input[name*='LinkedIn']"],
                    profile.linkedin_url,
                    fast_mode=fast_mode,
                )
            if profile.github_url:
                await fill_first(
                    page,
                    ["input[name='urls[GitHub]']", "input[name*='GitHub']"],
                    profile.github_url,
                    fast_mode=fast_mode,
                )

            await upload_first(
                page,
                ["input[name='resume']", "input[type='file'][name*='resume']", "input[type='file']"],
                resume_pdf_path,
            )
            if cover_letter:
                await fill_first(
                    page,
                    ["textarea[name='comments']", "textarea[name*='cover']", "textarea"],
                    cover_letter,
                    fast_mode=fast_mode,
                )

            cards = page.locator(".application-additional, .custom-question")
            count = await cards.count()
            for i in range(count):
                c_elem = cards.nth(i)
                label_elem = c_elem.locator(".text, label").first
                if await label_elem.count() == 0:
                    continue
                q_text = (await label_elem.inner_text()).strip()
                if not q_text:
                    continue
                q = ScreeningQuestion(text=q_text)
                res = await resolver.resolve(q)
                qa_records.append({
                    "question_text": q.text,
                    "answer_value": res.answer_value,
                    "resolution_tier": res.resolution_tier,
                    "confidence_score": res.confidence_score,
                    "user_verified": res.user_verified,
                })
                if on_qa_answered:
                    on_qa_answered(qa_records[-1])
                if not res.answer_value:
                    continue
                if await c_elem.locator("select").count() > 0:
                    try:
                        await c_elem.locator("select").first.select_option(label=res.answer_value)
                    except Exception:
                        try:
                            await c_elem.locator("select").first.select_option(value=res.answer_value)
                        except Exception:
                            pass
                elif await c_elem.locator("input[type='text'], textarea").count() > 0:
                    await human_type(
                        c_elem.locator("input[type='text'], textarea").first,
                        res.answer_value,
                        fast_mode=fast_mode,
                    )

            if submission_mode == "ASSISTED_REVIEW" and approval_event is not None:
                logger.info("Lever: Pausing for review approval...")
                await approval_event.wait()

            clicked = await click_first(
                page,
                ["#btn-submit", "button[type='submit']", "button:has-text('Submit application')", "button:has-text('Submit')"],
                timeout_ms=15000,
            )
            if not clicked:
                screenshot = await capture_screenshot(page, "lever_failure")
                return ApplicationSubmissionResult(
                    status="FAILED",
                    failure_stage="FINAL_SUBMIT",
                    failure_reason="Lever submit button was not found.",
                    screenshot_path=screenshot,
                    qa_audit_records=qa_records,
                )

            evidence = await capture_submission_evidence(page, "LEVER", "lever_submission")
            if not evidence.confirmed or not evidence.receipt:
                return unconfirmed_result("Lever", evidence, qa_records)

            return ApplicationSubmissionResult(
                status="SUBMITTED",
                confirmation_receipt=evidence.receipt,
                screenshot_path=evidence.screenshot_path,
                qa_audit_records=qa_records,
            )

        except Exception as e:
            logger.error("Lever submission failed: %s", e)
            screenshot = await capture_screenshot(page, "lever_failure")
            return ApplicationSubmissionResult(
                status="FAILED",
                failure_stage="FINAL_SUBMIT",
                failure_reason=str(e),
                screenshot_path=screenshot,
                qa_audit_records=qa_records,
            )
