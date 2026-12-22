"""Shared helpers for Playwright ATS adapters."""

from __future__ import annotations

from pathlib import Path
from typing import Iterable

from playwright.async_api import Page

from app.applier.adapters.base import ApplicationSubmissionResult
from app.applier.confirmation import ConfirmationEvidence
from app.applier.humanize import human_type


async def fill_first(
    page: Page,
    selectors: Iterable[str],
    value: str,
    *,
    fast_mode: bool = False,
) -> bool:
    """Fill the first matching visible input from a list of selectors."""
    if value is None:
        return False
    for selector in selectors:
        try:
            locator = page.locator(selector)
            if await locator.count() == 0:
                continue
            target = locator.first
            if not await target.is_visible() or not await target.is_enabled():
                continue
            await human_type(target, str(value), fast_mode=fast_mode)
            return True
        except Exception:
            continue
    return False


async def select_first(
    page: Page,
    selectors: Iterable[str],
    value: str,
) -> bool:
    """Select an option by label/value on the first matching select element."""
    if value is None:
        return False
    for selector in selectors:
        try:
            locator = page.locator(selector)
            if await locator.count() == 0:
                continue
            target = locator.first
            if not await target.is_visible() or not await target.is_enabled():
                continue
            try:
                await target.select_option(label=str(value))
                return True
            except Exception:
                await target.select_option(value=str(value))
                return True
        except Exception:
            continue
    return False


async def upload_first(
    page: Page,
    selectors: Iterable[str],
    file_path: Path | None,
) -> bool:
    """Set an input[type=file] from the first matching selector."""
    if not file_path or not file_path.is_file():
        return False
    for selector in selectors:
        try:
            locator = page.locator(selector)
            if await locator.count() == 0:
                continue
            await locator.first.set_input_files(str(file_path.resolve()))
            return True
        except Exception:
            continue
    return False


async def click_first(
    page: Page,
    selectors: Iterable[str],
    *,
    timeout_ms: int = 10000,
) -> bool:
    """Click the first visible enabled button from the selector list."""
    for selector in selectors:
        try:
            locator = page.locator(selector)
            count = await locator.count()
            for index in range(min(count, 5)):
                target = locator.nth(index)
                if not await target.is_visible() or not await target.is_enabled():
                    continue
                await target.click(timeout=timeout_ms)
                return True
        except Exception:
            continue
    return False


def unconfirmed_result(
    platform: str,
    evidence: ConfirmationEvidence,
    qa_records: list[dict],
) -> ApplicationSubmissionResult:
    """Return a safe non-success result when real confirmation is missing."""
    reason = (
        f"{platform} submission confirmation was not detected after clicking submit. "
        "The application may or may not have been sent; verify it in the browser before retrying."
    )
    return ApplicationSubmissionResult(
        status="PAUSED_FOR_REVIEW",
        confirmation_receipt=None,
        screenshot_path=evidence.screenshot_path,
        failure_stage="FINAL_SUBMIT",
        failure_reason=reason,
        qa_audit_records=qa_records,
    )
