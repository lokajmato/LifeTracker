"""APScheduler background jobs for Garmin sync, 20:30 review, morning catch-up, and Sunday digest."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

import aiosqlite
import httpx
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from google.auth.exceptions import GoogleAuthError
from googleapiclient.errors import HttpError

from app.ai.agent import LifeTrackerAgent
from app.config import Settings
from app.services.garmin_sync import GarminSyncClient
from app.services.gdrive_exporter import GoogleDriveExporter
from app.services.location_processor import process_day_locations

logger = logging.getLogger(__name__)

WAKEUP_BUFFER_MINUTES = 15

SendMessageFn = Callable[[str], Awaitable[None]]


def _parse_utc_timestamp(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
        if dt.tzinfo is None:
            return dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC)
    except ValueError:
        return None


async def run_morning_wakeup_catchup(
    conn: aiosqlite.Connection,
    settings: Settings,
    agent: LifeTrackerAgent,
    send_message: SendMessageFn,
    garmin_client: GarminSyncClient | None = None,
    now_utc: datetime | None = None,
) -> bool:
    """Send at most one morning follow-up ~15 min after wake-up when yesterday is unconfirmed."""
    current_utc = now_utc or datetime.now(UTC)
    tz = ZoneInfo(settings.app_timezone)
    now_local = current_utc.astimezone(tz)
    today_local = now_local.date().isoformat()
    yesterday_local = (now_local.date() - timedelta(days=1)).isoformat()

    async with conn.execute(
        """
        SELECT status, morning_followup_sent_at
        FROM daily_reviews
        WHERE local_date = ?
        """,
        (yesterday_local,),
    ) as cur:
        review_row = await cur.fetchone()

    if review_row is not None:
        if review_row["status"] in ("confirmed", "exported"):
            return False
        if review_row["morning_followup_sent_at"] is not None:
            return False

    async with conn.execute(
        "SELECT sleep_end_at FROM garmin_metrics_daily WHERE calendar_date = ?",
        (today_local,),
    ) as cur:
        sleep_row = await cur.fetchone()
    sleep_end_raw = sleep_row["sleep_end_at"] if sleep_row is not None else None

    if sleep_end_raw is None and garmin_client is not None:
        try:
            sleep_end_raw = await garmin_client.sync_sleep_only(conn, today_local)
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("Morning Garmin sleep check failed: %s", exc)

    sleep_end_utc = _parse_utc_timestamp(sleep_end_raw)
    wakeup_ready = (
        sleep_end_utc is not None
        and current_utc >= sleep_end_utc + timedelta(minutes=WAKEUP_BUFFER_MINUTES)
    )
    fallback_time = time(
        hour=settings.morning_catchup_fallback_hour,
        minute=settings.morning_catchup_fallback_minute,
    )
    fallback_ready = now_local.time() >= fallback_time

    if not wakeup_ready and not fallback_ready:
        return False

    review_text = await agent.generate_daily_review(yesterday_local, is_morning_catchup=True)
    await send_message(review_text)

    sent_at = current_utc.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    await conn.execute(
        """
        INSERT INTO daily_reviews (local_date, status, morning_followup_sent_at, updated_at)
        VALUES (?, 'awaiting_reply', ?, ?)
        ON CONFLICT(local_date) DO UPDATE SET
            morning_followup_sent_at = COALESCE(
                daily_reviews.morning_followup_sent_at,
                excluded.morning_followup_sent_at
            ),
            updated_at = excluded.updated_at
        """,
        (yesterday_local, sent_at, sent_at),
    )
    await conn.commit()
    return True


async def run_garmin_sync_job(
    conn: aiosqlite.Connection,
    settings: Settings,
    garmin_client: GarminSyncClient | None,
    now_utc: datetime | None = None,
) -> None:
    """Sync Garmin endpoints for today and yesterday if Garmin API is configured."""
    if garmin_client is None:
        return
    current_utc = now_utc or datetime.now(UTC)
    today_date = current_utc.astimezone(ZoneInfo(settings.app_timezone)).date()
    yesterday_date = today_date - timedelta(days=1)

    for target in (yesterday_date.isoformat(), today_date.isoformat()):
        try:
            res = await garmin_client.sync_date(conn, target)
            logger.info(
                "Scheduled Garmin sync date=%s synced=%d failed=%d",
                target,
                len(res.get("synced_endpoints", [])),
                len(res.get("failed_endpoints", [])),
            )
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("Scheduled Garmin sync failed for %s: %s", target, exc)


async def run_evening_pre_review_job(
    conn: aiosqlite.Connection,
    settings: Settings,
    garmin_client: GarminSyncClient | None,
    now_utc: datetime | None = None,
) -> None:
    """Run 20:15 Garmin sync and GPS stay-point clustering before the 20:30 review."""
    logger.info("Running scheduled job evening_pre_review")
    await run_garmin_sync_job(conn, settings, garmin_client, now_utc=now_utc)
    current_utc = now_utc or datetime.now(UTC)
    today_local = current_utc.astimezone(ZoneInfo(settings.app_timezone)).date().isoformat()
    async with httpx.AsyncClient() as client:
        await process_day_locations(
            conn,
            today_local,
            http_client=client,
            enable_nominatim=True,
            ongoing_until_utc=current_utc,
        )


async def run_evening_review_job(
    conn: aiosqlite.Connection,
    settings: Settings,
    agent: LifeTrackerAgent,
    send_message: SendMessageFn,
    now_utc: datetime | None = None,
) -> None:
    """Run 20:30 daily evening review and push summary to Telegram."""
    current_utc = now_utc or datetime.now(UTC)
    today_local = current_utc.astimezone(ZoneInfo(settings.app_timezone)).date().isoformat()
    logger.info("Running scheduled job evening_daily_review date=%s", today_local)
    reply = await agent.generate_daily_review(today_local, is_morning_catchup=False)
    await send_message(reply)


async def run_weekly_digest_job(
    conn: aiosqlite.Connection,
    settings: Settings,
    agent: LifeTrackerAgent,
    send_message: SendMessageFn,
    now_utc: datetime | None = None,
) -> None:
    """Run Sunday 19:00 weekly reflection & adaptive categorization proposal."""
    current_utc = now_utc or datetime.now(UTC)
    today_local = current_utc.astimezone(ZoneInfo(settings.app_timezone)).date().isoformat()
    logger.info("Running scheduled job sunday_weekly_digest date=%s", today_local)
    reply = await agent.generate_weekly_digest(today_local)
    await send_message(reply)


async def run_nightly_gdrive_export_job(
    conn: aiosqlite.Connection,
    settings: Settings,
    gdrive_exporter: GoogleDriveExporter | None = None,
    send_message: SendMessageFn | None = None,
    now_utc: datetime | None = None,
) -> dict[str, object]:
    """Run 02:30 nightly Google Sheets export, daily snapshot, and atomic SQLite backup."""
    exporter = gdrive_exporter or GoogleDriveExporter(settings)
    try:
        return await exporter.run_nightly_export(conn, now_utc=now_utc)
    except (OSError, ValueError, RuntimeError, GoogleAuthError, HttpError) as exc:
        logger.exception("Nightly Google Drive export failed")
        if send_message is not None:
            await send_message(f"⚠️ Nočná záloha na Google Drive zlyhala: {exc}")
        return {"status": "error", "error": str(exc)}


def create_scheduler(
    conn: aiosqlite.Connection,
    settings: Settings,
    agent: LifeTrackerAgent,
    send_message: SendMessageFn,
    garmin_client: GarminSyncClient | None = None,
    gdrive_exporter: GoogleDriveExporter | None = None,
) -> AsyncIOScheduler:
    """Configure APScheduler AsyncIOScheduler in Europe/Bratislava timezone."""
    tz = ZoneInfo(settings.app_timezone)
    scheduler = AsyncIOScheduler(
        timezone=tz,
        job_defaults={
            "coalesce": True,
            "max_instances": 1,
            "misfire_grace_time": 300,
        },
    )

    scheduler.add_job(
        run_morning_wakeup_catchup,
        trigger=CronTrigger(hour="6-10", minute="0,15,30,45", timezone=tz),
        kwargs={
            "conn": conn,
            "settings": settings,
            "agent": agent,
            "send_message": send_message,
            "garmin_client": garmin_client,
        },
        id="morning_wakeup_catchup_06_10",
        replace_existing=True,
    )
    scheduler.add_job(
        run_morning_wakeup_catchup,
        trigger=CronTrigger(hour=11, minute=0, timezone=tz),
        kwargs={
            "conn": conn,
            "settings": settings,
            "agent": agent,
            "send_message": send_message,
            "garmin_client": garmin_client,
        },
        id="morning_wakeup_catchup_11_00",
        replace_existing=True,
    )
    scheduler.add_job(
        run_garmin_sync_job,
        trigger=CronTrigger(hour=9, minute=0, timezone=tz),
        kwargs={
            "conn": conn,
            "settings": settings,
            "garmin_client": garmin_client,
        },
        id="garmin_morning_sync",
        replace_existing=True,
    )
    scheduler.add_job(
        run_evening_pre_review_job,
        trigger=CronTrigger(hour=20, minute=15, timezone=tz),
        kwargs={
            "conn": conn,
            "settings": settings,
            "garmin_client": garmin_client,
        },
        id="evening_pre_review",
        replace_existing=True,
    )
    scheduler.add_job(
        run_evening_review_job,
        trigger=CronTrigger(
            hour=settings.evening_review_hour,
            minute=settings.evening_review_minute,
            timezone=tz,
        ),
        kwargs={
            "conn": conn,
            "settings": settings,
            "agent": agent,
            "send_message": send_message,
        },
        id="evening_daily_review",
        replace_existing=True,
    )
    scheduler.add_job(
        run_weekly_digest_job,
        trigger=CronTrigger(
            day_of_week=settings.weekly_review_day,
            hour=settings.weekly_review_hour,
            minute=0,
            timezone=tz,
        ),
        kwargs={
            "conn": conn,
            "settings": settings,
            "agent": agent,
            "send_message": send_message,
        },
        id="sunday_weekly_digest",
        replace_existing=True,
    )
    scheduler.add_job(
        run_nightly_gdrive_export_job,
        trigger=CronTrigger(hour=2, minute=30, timezone=tz),
        kwargs={
            "conn": conn,
            "settings": settings,
            "gdrive_exporter": gdrive_exporter,
            "send_message": send_message,
        },
        id="nightly_gdrive_export",
        replace_existing=True,
    )
    return scheduler
