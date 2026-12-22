"""Greenhouse ATS Platform Adapter."""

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


class GreenhouseAdapter(BaseAdapter):
    """Adapter for Greenhouse board and embedded application pages."""

    platform_name = "GREENHOUSE"

    def can_handle(self, url: str, html: str = "") -> bool:
        if "greenhouse.io" in url.lower() or "gh_jid" in url.lower():
            return True
        if 'id="application_form"' in html or 'data-qa="greenhouse"' in html:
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
            logger.warning("Greenhouse: autonomous submission is disabled; forcing assisted review")
            submission_mode = "ASSISTED_REVIEW"

        try:
            logger.info("Greenhouse: Locating form fields")
            await page.wait_for_selector(
                "#first_name, input[name='first_name'], #application_form, form",
                state="visible",
                timeout=15000,
            )

            await fill_first(
                page,
                ["#first_name", "input[name='first_name']", "input[autocomplete='given-name']"],
                profile.first_name,
                fast_mode=fast_mode,
            )
            await fill_first(
                page,
                ["#last_name", "input[name='last_name']", "input[autocomplete='family-name']"],
                profile.last_name,
                fast_mode=fast_mode,
            )
            await fill_first(
                page,
                ["#email", "input[name='email']", "input[type='email']"],
                profile.email,
                fast_mode=fast_mode,
            )
            await fill_first(
                page,
                ["#phone", "input[name='phone']", "input[type='tel']"],
                profile.phone,
                fast_mode=fast_mode,
            )

            await upload_first(
                page,
                [
                    "input[type='file'][id*='resume']",
                    "input[type='file'][name*='resume']",
                    "input[type='file']",
                ],
                resume_pdf_path,
            )

            if cover_letter:
                await fill_first(
                    page,
                    ["#cover_letter", "textarea[id*='cover_letter']", "textarea[name*='cover']"],
                    cover_letter,
                    fast_mode=fast_mode,
                )

            # Custom questions in .field containers
            fields = page.locator(".field:has(input, select, textarea)")
            count = await fields.count()
            for i in range(count):
                f_elem = fields.nth(i)
                label_elem = f_elem.locator("label").first
                if await label_elem.count() == 0:
                    continue
                label_text = (await label_elem.inner_text()).strip()
                if not label_text or any(
                    x in label_text.lower()
                    for x in ("first name", "last name", "email", "phone", "resume", "cover letter")
                ):
                    continue

                q = ScreeningQuestion(text=label_text)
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

                if await f_elem.locator("select").count() > 0:
                    try:
                        await f_elem.locator("select").first.select_option(label=res.answer_value)
                    except Exception:
                        try:
                            await f_elem.locator("select").first.select_option(value=res.answer_value)
                        except Exception:
                            logger.debug("Greenhouse: could not select option %r", res.answer_value)
                elif await f_elem.locator("textarea").count() > 0:
                    await human_type(f_elem.locator("textarea").first, res.answer_value, fast_mode=fast_mode)
                elif await f_elem.locator("input[type='text'], input:not([type])").count() > 0:
                    await human_type(
                        f_elem.locator("input[type='text'], input:not([type])").first,
                        res.answer_value,
                        fast_mode=fast_mode,
                    )

            if submission_mode == "ASSISTED_REVIEW" and approval_event is not None:
                logger.info("Greenhouse: Pausing for review approval...")
                await approval_event.wait()

            clicked = await click_first(
                page,
                ["#submit_app", "button[type='submit']", "input[type='submit']", "button:has-text('Submit')"],
                timeout_ms=15000,
            )
            if not clicked:
                screenshot = await capture_screenshot(page, "greenhouse_failure")
                return ApplicationSubmissionResult(
                    status="FAILED",
                    failure_stage="FINAL_SUBMIT",
                    failure_reason="Greenhouse submit button was not found.",
                    screenshot_path=screenshot,
                    qa_audit_records=qa_records,
                )

            evidence = await capture_submission_evidence(
                page, "GREENHOUSE", "greenhouse_submission"
            )
            if not evidence.confirmed or not evidence.receipt:
                return unconfirmed_result("Greenhouse", evidence, qa_records)

            return ApplicationSubmissionResult(
                status="SUBMITTED",
                confirmation_receipt=evidence.receipt,
                screenshot_path=evidence.screenshot_path,
                qa_audit_records=qa_records,
            )

        except Exception as e:
            logger.error("Greenhouse submission failed: %s", e)
            screenshot = await capture_screenshot(page, "greenhouse_failure")
            return ApplicationSubmissionResult(
                status="FAILED",
                failure_stage="FINAL_SUBMIT",
                failure_reason=str(e),
                screenshot_path=screenshot,
                qa_audit_records=qa_records,
            )
