"""Write-only public ingest endpoints and minimal health check."""

import json
import logging
from datetime import UTC, datetime
from typing import Any, Literal
from zoneinfo import ZoneInfo

import aiosqlite
from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from app.ai.sanitizer import strip_url_query
from app.api.auth import require_gps_device, require_pc_device

logger = logging.getLogger(__name__)

MAX_GPS_BODY_BYTES = 2 * 1024 * 1024  # 2 MB
MAX_PC_BODY_BYTES = 5 * 1024 * 1024  # 5 MB

router = APIRouter()


class GeoJSONPoint(BaseModel):
    """GeoJSON Point geometry with [longitude, latitude] coordinate order."""

    model_config = ConfigDict(extra="ignore")

    type: Literal["Point"] = "Point"
    coordinates: tuple[float, float]

    @field_validator("coordinates")
    @classmethod
    def validate_lon_lat(cls, coords: tuple[float, float]) -> tuple[float, float]:
        lon, lat = coords
        if not (-180.0 <= lon <= 180.0):
            raise ValueError("Longitude must be between -180 and 180")
        if not (-90.0 <= lat <= 90.0):
            raise ValueError("Latitude must be between -90 and 90")
        return coords


class OverlandProperties(BaseModel):
    """Overland iOS location feature properties."""

    model_config = ConfigDict(extra="ignore")

    timestamp: datetime
    horizontal_accuracy: float | None = None
    speed: float | None = None
    altitude: float | None = None
    battery_level: float | None = None
    motion: list[str] | None = None
    wifi: str | None = None
    arrival_date: str | None = None
    departure_date: str | None = None


class OverlandFeature(BaseModel):
    """Single Overland GeoJSON Feature."""

    model_config = ConfigDict(extra="ignore")

    type: Literal["Feature"] = "Feature"
    geometry: GeoJSONPoint
    properties: OverlandProperties


class OverlandBatchPayload(BaseModel):
    """Overland batch upload payload."""

    model_config = ConfigDict(extra="ignore")

    locations: list[OverlandFeature] = Field(max_length=2000)


class PCEvent(BaseModel):
    """Single ActivityWatch PC activity interval."""

    model_config = ConfigDict(extra="ignore")

    bucket_type: Literal["window", "afk", "web"]
    started_at: datetime
    duration_seconds: float = Field(ge=0.0)
    app_name: str | None = None
    window_title: str | None = None
    url: str | None = None
    is_afk: bool = False


class PCBatchPayload(BaseModel):
    """ActivityWatch Windows sync batch payload."""

    model_config = ConfigDict(extra="ignore")

    events: list[PCEvent] = Field(max_length=5000)


async def _read_bounded_json(request: Request, max_bytes: int) -> Any:
    """Read and parse request JSON while enforcing an upper byte-size bound."""
    content_length = request.headers.get("content-length")
    if content_length is not None:
        try:
            declared_size = int(content_length)
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid Content-Length header",
            ) from exc
        if declared_size > max_bytes:
            raise HTTPException(
                status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                detail="Payload Too Large",
            )

    raw_body = await request.body()
    if len(raw_body) > max_bytes:
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            detail="Payload Too Large",
        )

    try:
        return json.loads(raw_body)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Invalid JSON payload",
        ) from exc


def _normalize_utc_and_local_date(dt: datetime, tz_name: str) -> tuple[str, str]:
    """Convert datetime to canonical UTC ISO-8601 string and local YYYY-MM-DD."""
    if dt.tzinfo is None:
        dt_utc = dt.replace(tzinfo=UTC)
    else:
        dt_utc = dt.astimezone(UTC)

    if dt_utc.microsecond:
        utc_iso = dt_utc.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    else:
        utc_iso = dt_utc.strftime("%Y-%m-%dT%H:%M:%SZ")

    local_date = dt_utc.astimezone(ZoneInfo(tz_name)).strftime("%Y-%m-%d")
    return utc_iso, local_date


def _parse_valid_visit_dt(value: str | None) -> datetime | None:
    """Parse an Overland CLVisit arrival_date/departure_date ignoring distant-past/future sentinels."""
    if not value or not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(cleaned)
    except ValueError:
        return None
    if not (2020 <= dt.year <= 2100):
        return None
    return dt


@router.get("/health")
async def health() -> dict[str, str]:
    """Minimal liveness endpoint returning no internal metadata."""
    return {"status": "ok"}


@router.post("/ingest/gps")
async def ingest_gps(
    request: Request,
    device_id: str = Depends(require_gps_device),
) -> dict[str, str]:
    """Idempotently ingest Overland GeoJSON GPS points for the authenticated iPhone."""
    raw_json = await _read_bounded_json(request, MAX_GPS_BODY_BYTES)
    try:
        payload = OverlandBatchPayload.model_validate(raw_json)
    except ValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=exc.errors(include_context=False, include_url=False),
        ) from exc

    db: aiosqlite.Connection = request.app.state.db
    tz_name: str = request.app.state.settings.app_timezone
    received_at = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

    rows: list[tuple[Any, ...]] = []
    for feature in payload.locations:
        lon, lat = feature.geometry.coordinates
        props = feature.properties
        visit_dts = [
            dt
            for dt in (
                _parse_valid_visit_dt(props.arrival_date),
                _parse_valid_visit_dt(props.departure_date),
            )
            if dt is not None
        ]
        if visit_dts:
            visit_motion_json = json.dumps(["stationary", "visit"])
            for visit_dt in visit_dts:
                recorded_at, local_date = _normalize_utc_and_local_date(visit_dt, tz_name)
                rows.append(
                    (
                        device_id,
                        recorded_at,
                        local_date,
                        lat,
                        lon,
                        props.horizontal_accuracy,
                        props.speed,
                        props.altitude,
                        props.battery_level,
                        visit_motion_json,
                        props.wifi,
                        received_at,
                    )
                )
            continue

        recorded_at, local_date = _normalize_utc_and_local_date(props.timestamp, tz_name)
        motion_json = json.dumps(props.motion) if props.motion is not None else None
        rows.append(
            (
                device_id,
                recorded_at,
                local_date,
                lat,
                lon,
                props.horizontal_accuracy,
                props.speed,
                props.altitude,
                props.battery_level,
                motion_json,
                props.wifi,
                received_at,
            )
        )

    inserted = 0
    if rows:
        changes_before = db.total_changes
        await db.executemany(
            """
            INSERT OR IGNORE INTO raw_gps_points (
                device_id, recorded_at, local_date, lat, lon,
                horizontal_accuracy_m, speed_mps, altitude_m,
                battery_level, motion_json, wifi_ssid, received_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )
        await db.commit()
        inserted = db.total_changes - changes_before

    logger.info(
        "POST /ingest/gps device=%s received=%d inserted=%d skipped=%d",
        device_id,
        len(rows),
        inserted,
        len(rows) - inserted,
    )

    # Exact response body required by Overland to clear its offline queue.
    return {"result": "ok"}


@router.post("/ingest/pc")
async def ingest_pc(
    request: Request,
    device_id: str = Depends(require_pc_device),
) -> dict[str, int]:
    """Idempotently ingest ActivityWatch events for the token-bound Windows PC."""
    raw_json = await _read_bounded_json(request, MAX_PC_BODY_BYTES)
    try:
        payload = PCBatchPayload.model_validate(raw_json)
    except ValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=exc.errors(include_context=False, include_url=False),
        ) from exc

    db: aiosqlite.Connection = request.app.state.db
    tz_name: str = request.app.state.settings.app_timezone
    received_at = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

    rows: list[tuple[Any, ...]] = []
    for event in payload.events:
        started_at, local_date = _normalize_utc_and_local_date(event.started_at, tz_name)
        event_url = strip_url_query(event.url) if event.url else event.url
        event_title = (
            strip_url_query(event.window_title, max_len=240)
            if event.bucket_type == "web" and event.window_title
            else event.window_title
        )
        rows.append(
            (
                device_id,
                event.bucket_type,
                started_at,
                event.duration_seconds,
                local_date,
                event.app_name,
                event_title,
                event_url,
                1 if event.is_afk else 0,
                received_at,
            )
        )

    inserted = 0
    if rows:
        changes_before = db.total_changes
        await db.executemany(
            """
            INSERT INTO raw_pc_events (
                device_id, bucket_type, started_at, duration_seconds,
                local_date, app_name, window_title, url, is_afk, received_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(device_id, bucket_type, started_at) DO UPDATE SET
                duration_seconds = excluded.duration_seconds,
                app_name = COALESCE(excluded.app_name, raw_pc_events.app_name),
                window_title = COALESCE(excluded.window_title, raw_pc_events.window_title),
                url = COALESCE(excluded.url, raw_pc_events.url),
                received_at = excluded.received_at
            WHERE excluded.duration_seconds > raw_pc_events.duration_seconds
            """,
            rows,
        )
        await db.commit()
        inserted = db.total_changes - changes_before

    skipped_duplicates = len(rows) - inserted
    logger.info(
        "POST /ingest/pc device=%s received=%d inserted=%d skipped=%d",
        device_id,
        len(rows),
        inserted,
        skipped_duplicates,
    )
    return {"inserted": inserted, "skipped_duplicates": skipped_duplicates}
