"""
Platform test reports: the full report (steps, error, screenshots) of the LATEST automated run
for each supported platform. Shown to admins in Admin > Platform Tests.

GET    /api/platform-reports                                  admin; latest report per platform (no image bytes)
GET    /api/platform-reports/{platform_id}/screenshots/{id}   admin; one screenshot's image bytes
PUT    /api/platform-reports/{platform_id}                    admin or automation key; replace the latest report
DELETE /api/platform-reports/{platform_id}                    admin; remove the report and its screenshots

One report per platform: each PUT replaces the previous report and deletes its screenshots, so
running Zoom twice leaves only the second run. Failed and aborted runs are reported the same way
as passing ones. The summary row on the user dashboard stays in /api/platform-health; this
endpoint only adds the detail behind it.

Auth is the same as platform_health.py: admin session token, or X-Automation-Key for the
test harness (rm-electron-ui-tests). Screenshots can show the tester's desktop, so reads are admin only.
"""
import base64
import binascii
import json
import logging
from datetime import datetime, timezone
from typing import List, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Response, status
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.platform_health import (
    FUTURE_SKEW,
    MAX_LATENCY_MS,
    SUPPORTED_PLATFORMS,
    _iso,
    _require_supported,
    require_admin_session,
    require_platform_writer,
)
from app.db.database import get_db
from app.db.models import PlatformTestReport, PlatformTestScreenshot

router = APIRouter()
logger = logging.getLogger("roundmate.platform_reports")

ReportStatus = Literal["operational", "warning", "failed"]
StepStatus = Literal["PASS", "FAIL", "SKIP"]

MAX_STEPS = 200
MAX_SCREENSHOTS = 12
MAX_SCREENSHOT_BYTES = 4 * 1024 * 1024
MAX_TOTAL_SCREENSHOT_BYTES = 20 * 1024 * 1024
MAX_TEXT = 4000
MAX_STEP_TEXT = 1000

# Accept only real images, identified by their magic bytes (the declared type is not trusted).
_IMAGE_SIGNATURES = (
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
)


def _sniff_image(data: bytes) -> Optional[str]:
    for sig, ctype in _IMAGE_SIGNATURES:
        if data.startswith(sig):
            return ctype
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def _naive_utc(v: Optional[datetime]) -> Optional[datetime]:
    if v is None:
        return None
    if v.tzinfo is not None:
        v = v.astimezone(timezone.utc).replace(tzinfo=None)
    if v > datetime.utcnow() + FUTURE_SKEW:
        raise ValueError("timestamp cannot be in the future")
    return v


class StepIn(BaseModel):
    section: Optional[str] = Field(default=None, max_length=200)
    name: str = Field(max_length=MAX_STEP_TEXT)
    expected: Optional[str] = Field(default=None, max_length=MAX_STEP_TEXT)
    actual: Optional[str] = Field(default=None, max_length=MAX_STEP_TEXT)
    status: StepStatus
    details: Optional[str] = Field(default=None, max_length=MAX_STEP_TEXT)


class ScreenshotIn(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    caption: Optional[str] = Field(default=None, max_length=500)
    data: str = Field(description="Base64-encoded PNG, JPEG or WebP")


class ReportIn(BaseModel):
    status: ReportStatus
    startedAt: Optional[datetime] = None
    finishedAt: datetime
    durationMs: Optional[int] = Field(default=None, ge=0, le=MAX_LATENCY_MS * 6)
    summary: Optional[str] = Field(default=None, max_length=MAX_TEXT)
    error: Optional[str] = Field(default=None, max_length=MAX_TEXT)
    host: Optional[str] = Field(default=None, max_length=255)
    steps: List[StepIn] = Field(default_factory=list, max_length=MAX_STEPS)
    screenshots: List[ScreenshotIn] = Field(default_factory=list, max_length=MAX_SCREENSHOTS)

    @field_validator("startedAt", "finishedAt")
    @classmethod
    def _ts(cls, v):
        return _naive_utc(v)

    @field_validator("summary", "error", "host")
    @classmethod
    def _blank_to_none(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        v = v.strip()
        return v or None


class ScreenshotOut(BaseModel):
    id: str
    name: str
    caption: Optional[str] = None
    contentType: str
    sizeBytes: int


class ReportOut(BaseModel):
    id: str
    status: ReportStatus
    startedAt: Optional[str] = None
    finishedAt: Optional[str] = None
    durationMs: Optional[int] = None
    summary: Optional[str] = None
    error: Optional[str] = None
    host: Optional[str] = None
    passed: int
    total: int
    steps: list
    screenshots: List[ScreenshotOut]
    updatedAt: Optional[str] = None
    source: Literal["automated", "manual"] = "automated"


def _shot_out(s) -> ScreenshotOut:
    return ScreenshotOut(id=s.id, name=s.name, caption=s.caption, contentType=s.content_type, sizeBytes=s.size_bytes)


def _to_out(row: PlatformTestReport, shots: List[ScreenshotOut]) -> ReportOut:
    try:
        steps = json.loads(row.steps_json or "[]")
    except ValueError:
        steps = []
    return ReportOut(
        id=row.platform_id,
        status=row.status,  # type: ignore[arg-type]
        startedAt=_iso(row.started_at),
        finishedAt=_iso(row.finished_at),
        durationMs=row.duration_ms,
        summary=row.summary,
        error=row.error,
        host=row.host,
        passed=row.passed_count or 0,
        total=row.total_count or 0,
        steps=steps if isinstance(steps, list) else [],
        screenshots=shots,
        updatedAt=_iso(row.updated_at),
        source="automated" if (row.updated_by or "").startswith("automation:") else "manual",
    )


def _decode_screenshots(items: List[ScreenshotIn]) -> List[tuple]:
    decoded, total = [], 0
    for i, item in enumerate(items):
        try:
            raw = base64.b64decode(item.data, validate=True)
        except (binascii.Error, ValueError):
            raise HTTPException(status_code=422, detail=f"Screenshot '{item.name}' is not valid base64.")
        if not raw:
            raise HTTPException(status_code=422, detail=f"Screenshot '{item.name}' is empty.")
        if len(raw) > MAX_SCREENSHOT_BYTES:
            raise HTTPException(status_code=413, detail=f"Screenshot '{item.name}' exceeds {MAX_SCREENSHOT_BYTES // (1024 * 1024)} MB.")
        ctype = _sniff_image(raw)
        if ctype is None:
            raise HTTPException(status_code=422, detail=f"Screenshot '{item.name}' is not a PNG, JPEG or WebP image.")
        total += len(raw)
        if total > MAX_TOTAL_SCREENSHOT_BYTES:
            raise HTTPException(status_code=413, detail=f"Screenshots exceed {MAX_TOTAL_SCREENSHOT_BYTES // (1024 * 1024)} MB in total.")
        decoded.append((i, item, ctype, raw))
    return decoded


@router.get("/platform-reports", response_model=List[ReportOut])
async def list_platform_reports(
    _admin: str = Depends(require_admin_session),
    db: AsyncSession = Depends(get_db),
):
    reports = (await db.execute(select(PlatformTestReport))).scalars().all()
    shot_rows = (
        await db.execute(
            select(
                PlatformTestScreenshot.id,
                PlatformTestScreenshot.platform_id,
                PlatformTestScreenshot.position,
                PlatformTestScreenshot.name,
                PlatformTestScreenshot.caption,
                PlatformTestScreenshot.content_type,
                PlatformTestScreenshot.size_bytes,
            ).order_by(PlatformTestScreenshot.position)
        )
    ).all()
    # Metadata only; image bytes are served one at a time by the screenshot endpoint.
    by_platform: dict = {}
    for r in shot_rows:
        by_platform.setdefault(r.platform_id, []).append(_shot_out(r))
    order = {pid: i for i, pid in enumerate(SUPPORTED_PLATFORMS)}
    rows = sorted((r for r in reports if r.platform_id in order), key=lambda r: order[r.platform_id])
    return [_to_out(r, by_platform.get(r.platform_id, [])) for r in rows]


@router.get("/platform-reports/{platform_id}/screenshots/{screenshot_id}")
async def get_platform_screenshot(
    platform_id: str,
    screenshot_id: str,
    _admin: str = Depends(require_admin_session),
    db: AsyncSession = Depends(get_db),
):
    pid = _require_supported(platform_id)
    shot = await db.get(PlatformTestScreenshot, screenshot_id)
    if shot is None or shot.platform_id != pid:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Screenshot not found")
    return Response(
        content=shot.data,
        media_type=shot.content_type,
        headers={"Cache-Control": "private, max-age=86400", "X-Content-Type-Options": "nosniff"},
    )


@router.put("/platform-reports/{platform_id}", response_model=ReportOut)
async def record_platform_report(
    platform_id: str,
    payload: ReportIn,
    writer: str = Depends(require_platform_writer),
    db: AsyncSession = Depends(get_db),
):
    pid = _require_supported(platform_id)
    if payload.startedAt and payload.startedAt > payload.finishedAt:
        raise HTTPException(status_code=422, detail="startedAt must not be after finishedAt")
    decoded = _decode_screenshots(payload.screenshots)
    steps = [s.model_dump(exclude_none=True) for s in payload.steps]
    passed = sum(1 for s in payload.steps if s.status == "PASS")

    # Replace: the previous run's screenshots go away with it (explicit delete; SQLite ignores FK cascades).
    await db.execute(delete(PlatformTestScreenshot).where(PlatformTestScreenshot.platform_id == pid))
    row = await db.get(PlatformTestReport, pid)
    if row is None:
        row = PlatformTestReport(platform_id=pid, status=payload.status, finished_at=payload.finishedAt)
        db.add(row)
    row.status = payload.status
    row.started_at = payload.startedAt
    row.finished_at = payload.finishedAt
    row.duration_ms = payload.durationMs
    row.summary = payload.summary
    row.error = payload.error
    row.host = payload.host
    row.steps_json = json.dumps(steps)
    row.passed_count = passed
    row.total_count = len(steps)
    row.updated_by = writer
    row.updated_at = datetime.utcnow()
    await db.flush()

    shots = []
    for position, item, ctype, raw in decoded:
        shot = PlatformTestScreenshot(
            platform_id=pid, position=position, name=item.name.strip(),
            caption=(item.caption or "").strip() or None, content_type=ctype, size_bytes=len(raw), data=raw,
        )
        db.add(shot)
        shots.append(shot)
    await db.flush()
    # Read ids before commit: committed instances may be expired, and async sessions can't lazy-load.
    shots_out = [_shot_out(s) for s in shots]
    await db.commit()
    await db.refresh(row)
    logger.info("Platform report recorded: %s=%s (%d/%d steps, %d screenshots) by %s",
                pid, payload.status, passed, len(steps), len(shots_out), writer)
    return _to_out(row, shots_out)


@router.delete("/platform-reports/{platform_id}", status_code=status.HTTP_204_NO_CONTENT)
async def clear_platform_report(
    platform_id: str,
    admin_email: str = Depends(require_admin_session),
    db: AsyncSession = Depends(get_db),
):
    pid = _require_supported(platform_id)
    await db.execute(delete(PlatformTestScreenshot).where(PlatformTestScreenshot.platform_id == pid))
    row = await db.get(PlatformTestReport, pid)
    if row is not None:
        await db.delete(row)
    await db.commit()
    logger.info("Platform report cleared: %s by %s", pid, admin_email)
    return None
