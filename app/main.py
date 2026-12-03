"""Single asyncio entrypoint for LifeTracker (FastAPI ingest + lifecycle hooks)."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.api.auth import InMemoryRateLimiter
from app.api.ingest import router as ingest_router
from app.config import Settings, get_settings
from app.db.connection import init_db


def create_app(settings: Settings | None = None) -> FastAPI:
    """Create and configure the FastAPI application with write-only ingest routes."""
    resolved_settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        conn = await init_db(resolved_settings.database_path)
        app.state.settings = resolved_settings
        app.state.db = conn
        app.state.rate_limiter = InMemoryRateLimiter(
            max_requests=resolved_settings.ingest_rate_limit_per_minute
        )
        try:
            yield
        finally:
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
