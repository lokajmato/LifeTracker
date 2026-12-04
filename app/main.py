"""Single asyncio entrypoint for LifeTracker (FastAPI + Telegram Long Polling + APScheduler)."""

from __future__ import annotations

import logging
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI
from telegram.ext import Updater

from app.ai.agent import LifeTrackerAgent
from app.ai.tools import LifeTrackerToolkit
from app.api.auth import InMemoryRateLimiter
from app.api.ingest import router as ingest_router
from app.bot.telegram_bot import BOT_COMMANDS, build_telegram_application, send_owner_message
from app.config import Settings, get_settings
from app.db.connection import init_db
from app.logging_setup import configure_logging
from app.scheduler.jobs import create_scheduler
from app.services.garmin_sync import GarminSyncClient
from app.services.gdrive_exporter import GoogleDriveExporter

logger = logging.getLogger(__name__)


def _is_real_secret(value: str) -> bool:
    stripped = value.strip()
    return bool(stripped) and not stripped.startswith("replace-with-")


def create_app(
    settings: Settings | None = None,
    enable_background_services: bool | None = None,
) -> FastAPI:
    """Create and configure the single-process LifeTracker FastAPI application."""
    resolved_settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        log_path = configure_logging(resolved_settings.log_level, resolved_settings.database_path)
        logger.info("Starting LifeTracker (log_file=%s)", log_path or "stdout-only")

        conn = await init_db(resolved_settings.database_path)
        toolkit = LifeTrackerToolkit(conn, tz_name=resolved_settings.app_timezone)
        agent = LifeTrackerAgent(conn, resolved_settings, toolkit=toolkit)
        garmin_client = (
            GarminSyncClient(resolved_settings.garmin_personal_api_key)
            if _is_real_secret(resolved_settings.garmin_personal_api_key)
            else None
        )
        gdrive_exporter = GoogleDriveExporter(resolved_settings)

        app.state.settings = resolved_settings
        app.state.db = conn
        app.state.rate_limiter = InMemoryRateLimiter(
            max_requests=resolved_settings.ingest_rate_limit_per_minute
        )
        app.state.toolkit = toolkit
        app.state.agent = agent
        app.state.garmin_client = garmin_client
        app.state.gdrive_exporter = gdrive_exporter
        app.state.tg_app = None
        app.state.tg_updater = None
        app.state.scheduler = None

        bg_enabled = (
            enable_background_services
            if enable_background_services is not None
            else not bool(os.environ.get("PYTEST_CURRENT_TEST"))
        )
        should_start_bot = (
            bg_enabled
            and _is_real_secret(resolved_settings.telegram_bot_token)
            and resolved_settings.allowed_telegram_user_id > 0
        )

        tg_app: Any = None
        tg_updater: Updater | None = None
        scheduler: Any = None

        if should_start_bot:
            tg_app = build_telegram_application(
                resolved_settings,
                conn,
                agent,
                garmin_client=garmin_client,
                gdrive_exporter=gdrive_exporter,
            )
            tg_updater = Updater(bot=tg_app.bot, update_queue=tg_app.update_queue)
            await tg_updater.initialize()
            await tg_app.initialize()
            await tg_app.start()
            await tg_app.bot.set_my_commands(BOT_COMMANDS)
            await tg_updater.start_polling(drop_pending_updates=False)

            async def _send_owner(text: str) -> None:
                await send_owner_message(
                    tg_app.bot, resolved_settings.allowed_telegram_user_id, text
                )

            scheduler = create_scheduler(
                conn=conn,
                settings=resolved_settings,
                agent=agent,
                send_message=_send_owner,
                garmin_client=garmin_client,
                gdrive_exporter=gdrive_exporter,
            )
            scheduler.start()
            app.state.tg_app = tg_app
            app.state.tg_updater = tg_updater
            app.state.scheduler = scheduler
            logger.info("Telegram Long Polling and APScheduler started")
        else:
            logger.info("Background bot/scheduler skipped (test mode or Telegram credentials unset)")

        try:
            yield
        finally:
            if scheduler is not None:
                scheduler.shutdown(wait=False)
            if tg_updater is not None:
                await tg_updater.stop()
                await tg_updater.shutdown()
            if tg_app is not None:
                await tg_app.stop()
                await tg_app.shutdown()
            await conn.close()

    application = FastAPI(
        title="LifeTracker",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    application.include_router(ingest_router)
    return application


app = create_app()
