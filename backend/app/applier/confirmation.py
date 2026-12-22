"""Real ATS submission confirmation detection and evidence capture.

The app must never report a submission as successful without evidence from the
actual confirmation page. This module inspects the live Playwright page after
the submit click, extracts a real receipt/confirmation message, and captures a
screenshot in the application data directory.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
import uuid
from dataclasses import dataclass
from typing import Iterable

from playwright.async_api import Page

from app.config import get_settings

logger = logging.getLogger(__name__)


@dataclass
class ConfirmationEvidence:
    confirmed: bool
    receipt: str | None = None
    evidence: str | None = None
    url: str | None = None
    screenshot_path: str | None = None


# Visible confirmation text patterns. Keep these specific: generic words like
# "submit application" appear on the form before submission and are not proof.
_CONFIRMATION_TEXT_RE = re.compile(
    r"(thank you for applying|thanks for applying|"
    r"application (?:has been |was )?(?:successfully )?(?:submitted|received)|"
    r"we(?:'ve| have) received your application|"
    r"your application (?:has been |was )?(?:submitted|received|sent)|"
    r"application sent|successfully (?:submitted|applied))",
    re.IGNORECASE,
)

_CONFIRMATION_SELECTORS: dict[str, list[str]] = {
    "MOCK_ATS": [
        "#confirmation[data-status='SUBMITTED']",
        "#confirmation[data-test='confirmation']",
        "#confirmation",
    ],
    "GREENHOUSE": [
        "#application_confirmation",
        "[data-qa='application-submitted']",
        "[data-testid='application-submitted']",
        ".application-confirmation",
        "[data-qa='confirmation']",
    ],
    "LEVER": [
        ".application-confirmation",
        "[data-qa='application-submitted']",
        "[data-testid='application-submitted']",
        ".postings-application-confirmation",
    ],
    "ASHBY": [
        "[data-testid='application-submitted']",
        "[data-testid*='confirmation']",
        "[data-ashby='confirmation']",
        ".ashby-application-confirmation",
    ],
    "WORKDAY": [
        "[data-automation-id='confirmationPage']",
        "[data-automation-id='confirmation-page']",
        "[data-automation-id*='confirmation']",
        "[data-automation-id='applicationSubmitted']",
    ],
    "LINKEDIN": [
        "div[data-test-modal-id='post-apply-modal']",
        "[data-test-modal-id='post-apply-modal']",
        ".artdeco-inline-feedback--success",
        "[data-test-id='post-apply-modal']",
    ],
}

_RECEIPT_SELECTORS: list[str] = [
    "[data-test='receipt']",
    "[data-testid*='receipt']",
    "[data-testid*='confirmation']",
    "[data-qa*='receipt']",
    "[data-qa*='confirmation']",
    "[data-automation-id*='receipt']",
    "[data-automation-id*='confirmation']",
    "#application_confirmation [data-testid*='id']",
    ".application-confirmation",
]

_LABELED_RECEIPT_RE = re.compile(
    r"(?:confirmation|reference|application|receipt|candidate)\s*"
    r"(?:id|number|no\.?|code|#)\s*[:#\-]?\s*"
    r"([A-Za-z0-9][A-Za-z0-9_-]{2,})",
    re.IGNORECASE,
)
_KEYWORD_RECEIPT_RE = re.compile(
    r"(?:confirmation|reference|receipt)\s*[:#]?\s*([A-Za-z0-9][A-Za-z0-9_-]{3,})",
    re.IGNORECASE,
)
_ID_TOKEN_RE = re.compile(r"\b([A-Z0-9]{2,}(?:[-_][A-Z0-9]+)+)\b")


def _clean(text: str | None) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def _confirmation_snippet(text: str) -> str | None:
    cleaned = _clean(text)
    if not cleaned:
        return None
    match = _CONFIRMATION_TEXT_RE.search(cleaned)
    if not match:
        return None
    start = max(0, match.start() - 80)
    end = min(len(cleaned), match.end() + 160)
    snippet = cleaned[start:end].strip(" -:;")
    return snippet[:300] or cleaned[:300]


def _extract_receipt(text: str | None) -> str | None:
    cleaned = _clean(text)
    if not cleaned:
        return None
    for pattern in (_LABELED_RECEIPT_RE, _KEYWORD_RECEIPT_RE):
        for match in pattern.finditer(cleaned):
            token = match.group(1).strip(".,;:")
            if token and any(ch.isdigit() for ch in token):
                return token[:120]
    for match in _ID_TOKEN_RE.finditer(cleaned):
        token = match.group(1).strip(".,;:")
        if token and any(ch.isdigit() for ch in token) and len(token) >= 5:
            return token[:120]
    return None


async def _visible_text(page: Page, selectors: Iterable[str], limit: int = 5) -> str | None:
    for selector in selectors:
        try:
            locator = page.locator(selector)
            count = await locator.count()
            for index in range(min(count, limit)):
                candidate = locator.nth(index)
                if await candidate.is_visible():
                    text = _clean(await candidate.inner_text())
                    if text:
                        return text
        except Exception:
            continue
    return None


async def _body_text(page: Page) -> str:
    try:
        return _clean(await page.locator("body").inner_text(timeout=1500))
    except Exception:
        return ""


async def capture_screenshot(page: Page, prefix: str) -> str | None:
    """Capture a PNG under the application data directory and return its path."""
    try:
        settings = get_settings()
        screenshot_dir = settings.data_dir / "screenshots"
        screenshot_dir.mkdir(parents=True, exist_ok=True)
        safe_prefix = re.sub(r"[^A-Za-z0-9_-]+", "_", prefix).strip("_") or "submission"
        path = screenshot_dir / f"{safe_prefix}_{uuid.uuid4().hex[:8]}.png"
        await page.screenshot(path=str(path), full_page=True)
        return str(path)
    except Exception as exc:
        logger.warning("Could not capture submission screenshot: %s", exc)
        return None


async def wait_for_confirmation(
    page: Page,
    platform: str,
    timeout_ms: int = 15000,
) -> ConfirmationEvidence:
    """Wait for real confirmation evidence after clicking submit."""
    key = (platform or "").upper()
    selectors = _CONFIRMATION_SELECTORS.get(key, []) + [
        "[data-testid='application-submitted']",
        "[data-testid='submission-confirmation']",
    ]
    deadline = time.monotonic() + max(timeout_ms, 0) / 1000.0
    last_url = page.url

    while True:
        last_url = page.url
        # 1. Explicit platform confirmation element + receipt text.
        for selector in selectors:
            try:
                locator = page.locator(selector)
                count = await locator.count()
                for index in range(min(count, 5)):
                    candidate = locator.nth(index)
                    if not await candidate.is_visible():
                        continue
                    element_text = _clean(await candidate.inner_text())
                    body_text = await _body_text(page)
                    combined = f"{element_text} {body_text}".strip()
                    receipt = (
                        _extract_receipt(element_text)
                        or await _visible_receipt(page)
                        or _extract_receipt(body_text)
                        or _confirmation_snippet(element_text)
                        or _confirmation_snippet(body_text)
                    )
                    if receipt:
                        return ConfirmationEvidence(
                            confirmed=True,
                            receipt=receipt,
                            evidence=combined[:500],
                            url=last_url,
                        )
            except Exception:
                continue

        # 2. Receipt element visible even if the platform selector is generic.
        receipt_text = await _visible_receipt(page)
        if receipt_text:
            body_text = await _body_text(page)
            if _confirmation_snippet(body_text) or _extract_receipt(receipt_text):
                return ConfirmationEvidence(
                    confirmed=True,
                    receipt=receipt_text,
                    evidence=body_text[:500],
                    url=last_url,
                )

        # 3. Real confirmation text in the page body.
        body_text = await _body_text(page)
        snippet = _confirmation_snippet(body_text)
        if snippet:
            receipt = _extract_receipt(body_text) or snippet
            return ConfirmationEvidence(
                confirmed=True,
                receipt=receipt,
                evidence=snippet,
                url=last_url,
            )

        if time.monotonic() >= deadline:
            break
        await asyncio.sleep(0.25)

    return ConfirmationEvidence(confirmed=False, receipt=None, evidence=None, url=last_url)


async def _visible_receipt(page: Page) -> str | None:
    text = await _visible_text(page, _RECEIPT_SELECTORS)
    if not text:
        return None
    return _extract_receipt(text) or text[:300]


async def capture_submission_evidence(
    page: Page,
    platform: str,
    prefix: str,
    timeout_ms: int = 15000,
) -> ConfirmationEvidence:
    """Wait for confirmation, capture a screenshot, and return all evidence."""
    evidence = await wait_for_confirmation(page, platform, timeout_ms=timeout_ms)
    evidence.screenshot_path = await capture_screenshot(page, prefix)
    return evidence
