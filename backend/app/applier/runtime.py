"""Dedicated Automation Browser Runtime Manager (§3, §12).

Manages a dedicated Chrome persistent context with persistent storage state.
No extension, no CDP attach to daily Chrome. Visible window on user desktop.
"""

from __future__ import annotations

import asyncio
import logging
import os
from typing import Any

from playwright.async_api import BrowserContext, Page, Playwright, async_playwright

from app.config import get_settings
from app.schemas.settings import BrowserStatusResponse

logger = logging.getLogger(__name__)


class BrowserRuntimeManager:
    """Singleton manager for the dedicated automation browser context."""

    _instance: BrowserRuntimeManager | None = None

    def __init__(self) -> None:
        self._playwright: Playwright | None = None
        self._context: BrowserContext | None = None
        self._lock = asyncio.Lock()
        self._is_running = False

    @classmethod
    def get_instance(cls) -> BrowserRuntimeManager:
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    @property
    def is_running(self) -> bool:
        return self._is_running and self._context is not None

    async def get_status(self) -> BrowserStatusResponse:
        """Probe browser status and logged-in platforms."""
        settings = get_settings()
        profile_path = str(settings.browser_profile)
        logged_in: dict[str, bool] = {"linkedin": False, "greenhouse": False, "lever": False, "workday": False}

        if self.is_running and self._context:
            try:
                cookies = await self._context.cookies()
                for c in cookies:
                    domain = c.get("domain", "").lower()
                    if "linkedin.com" in domain and c.get("name") == "li_at":
                        logged_in["linkedin"] = True
                    if "greenhouse.io" in domain:
                        logged_in["greenhouse"] = True
                    if "lever.co" in domain:
                        logged_in["lever"] = True
                    if "myworkdayjobs.com" in domain:
                        logged_in["workday"] = True
            except Exception as e:
                logger.warning("Failed to probe browser cookies: %s", e)

        return BrowserStatusResponse(
            running=self.is_running,
            executable=os.getenv("AUTOJOB_BROWSER_EXECUTABLE"),
            profile_path=profile_path,
            logged_in=logged_in,
        )

    def _on_close(self, context: BrowserContext) -> None:
        if self._context is context:
            self._is_running = False
            self._context = None

    async def get_or_launch_context(self, headless_override: bool | None = None) -> BrowserContext:
        """Get active browser context or launch persistent context."""
        async with self._lock:
            if self._context is not None and self._is_running:
                return self._context

            settings = get_settings()
            profile_dir = settings.browser_profile
            profile_dir.mkdir(parents=True, exist_ok=True)

            headless = headless_override
            if headless is None:
                env_hl = os.getenv("AUTOJOB_HEADLESS", "").lower().strip()
                if env_hl in ("1", "true", "yes"):
                    headless = True
                elif env_hl in ("0", "false", "no"):
                    headless = False
                else:
                    headless = getattr(settings, "browser_headless", False)

            if self._playwright is None:
                self._playwright = await async_playwright().start()
            launch_args = [
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-blink-features=AutomationControlled",
            ]
            attempts: list[dict[str, Any]] = [{}]
            # If Playwright's bundled Chromium is unavailable (common in a
            # bundled worker install), fall back to an installed Chromium-based
            # browser so browser automation still works.
            attempts.extend([{"channel": "msedge"}, {"channel": "chrome"}])
            last_error: Exception | None = None
            for extra in attempts:
                try:
                    self._context = await self._playwright.chromium.launch_persistent_context(
                        user_data_dir=str(profile_dir),
                        headless=headless,
                        viewport={"width": 1280, "height": 900},
                        args=launch_args,
                        **extra,
                    )
                    self._context.on("close", self._on_close)
                    self._is_running = True
                    channel = extra.get("channel", "bundled-chromium")
                    logger.info(
                        "Launched dedicated automation browser (%s, headless=%s) at %s",
                        channel,
                        headless,
                        profile_dir,
                    )
                    return self._context
                except Exception as exc:
                    last_error = exc
                    logger.warning(
                        "Automation browser launch failed (%s): %s",
                        extra.get("channel", "bundled-chromium"),
                        exc,
                    )
            if self._playwright:
                try:
                    await self._playwright.stop()
                except Exception:
                    pass
                self._playwright = None
            self._context = None
            self._is_running = False
            raise RuntimeError(
                "Could not launch the automation browser. Install Playwright Chromium "
                "or use a system with Microsoft Edge/Google Chrome installed. "
                f"Last error: {last_error}"
            )

    async def new_page(self, headless_override: bool | None = None) -> Page:
        """Create and return a new browser page with a sane default timeout."""
        ctx = await self.get_or_launch_context(headless_override=headless_override)
        page = await ctx.new_page()
        page.set_default_timeout(15000)
        page.set_default_navigation_timeout(30000)
        return page

    async def close(self) -> None:
        """Close browser context and stop playwright."""
        async with self._lock:
            if self._context:
                try:
                    await self._context.close()
                except Exception as e:
                    logger.warning("Error closing browser context: %s", e)
                self._context = None
            if self._playwright:
                try:
                    await self._playwright.stop()
                except Exception as e:
                    logger.warning("Error stopping playwright: %s", e)
                self._playwright = None
            self._is_running = False
            logger.info("Dedicated automation browser closed.")


def get_browser_manager() -> BrowserRuntimeManager:
    return BrowserRuntimeManager.get_instance()
