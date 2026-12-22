"""Workday ATS Platform Adapter."""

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
from app.schemas.profile import CandidateProfileOut

logger = logging.getLogger(__name__)


class WorkdayAdapter(BaseAdapter):
    """Adapter for Workday tenant portals (*.myworkdayjobs.com)."""

    platform_name = "WORKDAY"

    def can_handle(self, url: str, html: str = "") -> bool:
        if "myworkdayjobs.com" in url.lower():
            return True
        if 'data-automation-id="workday"' in html or "workday" in html.lower():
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
        if submission_mode != "ASSISTED_REVIEW":
            logger.warning("Workday: autonomous submission is disabled; forcing assisted review")
            submission_mode = "ASSISTED_REVIEW"

        try:
            logger.info("Workday: Starting application workflow")
            await page.wait_for_load_state("domcontentloaded", timeout=15000)

            apply_manually = page.locator(
                "[data-automation-id='applyManually'], button:has-text('Apply Manually')"
            )
            if await apply_manually.count() > 0 and await apply_manually.first.is_visible():
                await apply_manually.first.click()
                try:
                    await page.wait_for_load_state("domcontentloaded", timeout=10000)
                except Exception:
                    pass

            parts = profile.full_name.split()
            first_name = getattr(profile, "first_name", parts[0] if parts else "Candidate")
            last_name = getattr(profile, "last_name", parts[-1] if len(parts) > 1 else "Candidate")

            await fill_first(
                page,
                [
                    "[data-automation-id='legalNameSection_firstName']",
                    "input[name='firstName']",
                    "input[autocomplete='given-name']",
                ],
                first_name,
                fast_mode=fast_mode,
            )
            await fill_first(
                page,
                [
                    "[data-automation-id='legalNameSection_lastName']",
                    "input[name='lastName']",
                    "input[autocomplete='family-name']",
                ],
                last_name,
                fast_mode=fast_mode,
            )
            await fill_first(
                page,
                ["[data-automation-id='email']", "input[type='email']", "input[name*='email' i]"],
                profile.email,
                fast_mode=fast_mode,
            )
            await fill_first(
                page,
                ["[data-automation-id='phone-number']", "input[type='tel']", "input[name*='phone' i]"],
                profile.phone,
                fast_mode=fast_mode,
            )
            await upload_first(
                page,
                ["input[type='file'][data-automation-id*='resume' i]", "input[type='file']"],
                resume_pdf_path,
            )

            if submission_mode == "ASSISTED_REVIEW" and approval_event is not None:
                logger.info("Workday: Pausing for review approval...")
                await approval_event.wait()

            clicked = await click_first(
                page,
                [
                    "button:has-text('Submit')",
                    "[data-automation-id='submit']",
                    "[data-automation-id='bottom-navigation-next-button']",
                ],
                timeout_ms=15000,
            )
            if not clicked:
                screenshot = await capture_screenshot(page, "workday_failure")
                return ApplicationSubmissionResult(
                    status="FAILED",
                    failure_stage="FINAL_SUBMIT",
                    failure_reason="Workday submit button was not found.",
                    screenshot_path=screenshot,
                    qa_audit_records=qa_records,
                )

            evidence = await capture_submission_evidence(page, "WORKDAY", "workday_submission")
            if not evidence.confirmed or not evidence.receipt:
                return unconfirmed_result("Workday", evidence, qa_records)

            return ApplicationSubmissionResult(
                status="SUBMITTED",
                confirmation_receipt=evidence.receipt,
                screenshot_path=evidence.screenshot_path,
                qa_audit_records=qa_records,
            )

        except Exception as e:
            logger.error("Workday submission failed: %s", e)
            screenshot = await capture_screenshot(page, "workday_failure")
            return ApplicationSubmissionResult(
                status="FAILED",
                failure_stage="FINAL_SUBMIT",
                failure_reason=str(e),
                screenshot_path=screenshot,
                qa_audit_records=qa_records,
            )
