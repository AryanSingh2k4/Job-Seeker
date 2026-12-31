"""Browser management routes for JobSeeker (§7.5)."""

from __future__ import annotations

from fastapi import APIRouter

from app.applier.runtime import get_browser_manager
from app.schemas.settings import BrowserStatusResponse

router = APIRouter(prefix="/browser", tags=["browser"])


@router.get("/status", response_model=BrowserStatusResponse)
async def get_browser_status() -> BrowserStatusResponse:
    return await get_browser_manager().get_status()


@router.post("/launch", response_model=BrowserStatusResponse)
async def launch_browser() -> BrowserStatusResponse:
    manager = get_browser_manager()
    await manager.get_or_launch_context()
    return await get_browser_status()


@router.post("/close", response_model=BrowserStatusResponse)
async def close_browser() -> BrowserStatusResponse:
    manager = get_browser_manager()
    await manager.close()
    return await get_browser_status()
