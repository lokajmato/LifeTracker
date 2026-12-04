"""GPS stay-point clustering, travel detection, and cached OSM Nominatim lookup."""

import asyncio
import json
import logging
import math
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from statistics import median
from typing import Any

import aiosqlite
import httpx

logger = logging.getLogger(__name__)

MAX_ACCURACY_M = 150.0
STAY_RADIUS_M = 150.0
STAY_MIN_DURATION_SECONDS = 15 * 60
TRAVEL_MIN_DISTANCE_M = 500.0
NOMINATIM_URL = "https://nominatim.openstreetmap.org/reverse"
NOMINATIM_USER_AGENT = "LifeTracker/0.1 (personal self-hosted tracker)"

_EARTH_RADIUS_M = 6_371_000.0
_last_nominatim_call_monotonic: float = 0.0


@dataclass(frozen=True)
class GPSPoint:
    """Normalized raw GPS point for clustering."""

    recorded_at: str
    ts: datetime
    lat: float
    lon: float
    accuracy_m: float | None = None


@dataclass(frozen=True)
class RawSegment:
    """Intermediate stay or travel segment before place/address enrichment."""

    segment_type: str  # 'stay' | 'travel'
    started_at: str
    ended_at: str
    duration_minutes: int
    center_lat: float | None = None
    center_lon: float | None = None
    distance_km: float | None = None


def haversine_meters(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Return great-circle distance in meters between two WGS84 coordinates."""
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    d_phi = math.radians(lat2 - lat1)
    d_lambda = math.radians(lon2 - lon1)

    a = (
        math.sin(d_phi / 2.0) ** 2
        + math.cos(phi1) * math.cos(phi2) * (math.sin(d_lambda / 2.0) ** 2)
    )
    c = 2.0 * math.atan2(math.sqrt(a), math.sqrt(1.0 - a))
    return _EARTH_RADIUS_M * c


def _parse_iso_utc(value: str) -> datetime:
    """Parse an ISO-8601 timestamp string into a UTC-aware datetime."""
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _path_distance_meters(points: list[GPSPoint]) -> float:
    """Compute cumulative Haversine distance across consecutive GPS points."""
    total = 0.0
    for idx in range(1, len(points)):
        total += haversine_meters(
            points[idx - 1].lat,
            points[idx - 1].lon,
            points[idx].lat,
            points[idx].lon,
        )
    return total


def _build_travel_segment(slice_points: list[GPSPoint]) -> RawSegment | None:
    """Build a travel segment from a non-empty point slice if thresholds are met."""
    if len(slice_points) < 2:
        return None
    duration_sec = (slice_points[-1].ts - slice_points[0].ts).total_seconds()
    if duration_sec < 60:
        return None
    distance_m = _path_distance_meters(slice_points)
    if distance_m <= TRAVEL_MIN_DISTANCE_M:
        return None
    return RawSegment(
        segment_type="travel",
        started_at=slice_points[0].recorded_at,
        ended_at=slice_points[-1].recorded_at,
        duration_minutes=max(1, round(duration_sec / 60.0)),
        distance_km=round(distance_m / 1000.0, 2),
    )


def cluster_day_points(
    points: list[GPSPoint],
    ongoing_until_utc: datetime | None = None,
) -> list[RawSegment]:
    """Cluster chronological GPS points into stay-points and travel segments."""
    valid = [
        p
        for p in points
        if p.accuracy_m is None or p.accuracy_m <= MAX_ACCURACY_M
    ]
    valid.sort(key=lambda p: p.ts)

    n = len(valid)
    if n == 0 or (n < 2 and ongoing_until_utc is None):
        return []

    stays_with_bounds: list[tuple[int, int, RawSegment]] = []
    i = 0
    while i < n:
        j = i + 1
        while j < n and haversine_meters(valid[i].lat, valid[i].lon, valid[j].lat, valid[j].lon) <= STAY_RADIUS_M:
            j += 1

        end_idx = j - 1
        effective_end_ts = valid[end_idx].ts
        effective_end_iso = valid[end_idx].recorded_at
        is_ongoing_tail = False
        if (
            end_idx == n - 1
            and ongoing_until_utc is not None
            and ongoing_until_utc > valid[end_idx].ts
            and (ongoing_until_utc - valid[i].ts).total_seconds() <= 16 * 3600
        ):
            effective_end_ts = ongoing_until_utc
            effective_end_iso = ongoing_until_utc.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
            is_ongoing_tail = True

        duration_sec = (effective_end_ts - valid[i].ts).total_seconds()
        if (end_idx > i or is_ongoing_tail) and duration_sec >= STAY_MIN_DURATION_SECONDS:
            cluster = valid[i:j]
            stay = RawSegment(
                segment_type="stay",
                started_at=valid[i].recorded_at,
                ended_at=effective_end_iso,
                duration_minutes=max(1, round(duration_sec / 60.0)),
                center_lat=float(median([p.lat for p in cluster])),
                center_lon=float(median([p.lon for p in cluster])),
            )
            stays_with_bounds.append((i, end_idx, stay))
            i = j
        else:
            i += 1

    segments: list[RawSegment] = [stay for _, _, stay in stays_with_bounds]

    if not stays_with_bounds:
        travel = _build_travel_segment(valid)
        if travel is not None:
            segments.append(travel)
        return segments

    # Leading travel before first stay
    first_start = stays_with_bounds[0][0]
    if first_start > 0:
        travel = _build_travel_segment(valid[0 : first_start + 1])
        if travel is not None:
            segments.append(travel)

    # Inter-stay travel segments (including boundary points of adjacent stays)
    for idx in range(len(stays_with_bounds) - 1):
        prev_end = stays_with_bounds[idx][1]
        next_start = stays_with_bounds[idx + 1][0]
        if next_start > prev_end:
            travel = _build_travel_segment(valid[prev_end : next_start + 1])
            if travel is not None:
                segments.append(travel)

    # Trailing travel after last stay
    last_end = stays_with_bounds[-1][1]
    if last_end < n - 1:
        travel = _build_travel_segment(valid[last_end:n])
        if travel is not None:
            segments.append(travel)

    segments.sort(key=lambda s: (s.started_at, 0 if s.segment_type == "stay" else 1))
    return segments


def match_known_place(
    lat: float,
    lon: float,
    known_places: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Return the closest known_place within its radius_m, or None."""
    best_place: dict[str, Any] | None = None
    best_distance = float("inf")

    for place in known_places:
        dist = haversine_meters(lat, lon, float(place["lat"]), float(place["lon"]))
        radius = float(place.get("radius_m", 200))
        if dist <= radius and dist < best_distance:
            best_distance = dist
            best_place = place

    return best_place


async def reverse_geocode_cached(
    conn: aiosqlite.Connection,
    lat: float,
    lon: float,
    http_client: httpx.AsyncClient | None = None,
    enable_nominatim: bool = True,
    min_interval_sec: float = 1.0,
) -> str | None:
    """Resolve address from local geocoding_cache or politely via OSM Nominatim."""
    global _last_nominatim_call_monotonic

    lat_grid = round(lat, 3)
    lon_grid = round(lon, 3)

    async with conn.execute(
        "SELECT display_name FROM geocoding_cache WHERE lat_grid = ? AND lon_grid = ?",
        (lat_grid, lon_grid),
    ) as cursor:
        cached = await cursor.fetchone()
    if cached is not None:
        return cached["display_name"]

    if not enable_nominatim or http_client is None:
        return None

    elapsed = time.monotonic() - _last_nominatim_call_monotonic
    if elapsed < min_interval_sec and _last_nominatim_call_monotonic > 0.0:
        await asyncio.sleep(min_interval_sec - elapsed)

    _last_nominatim_call_monotonic = time.monotonic()

    try:
        response = await http_client.get(
            NOMINATIM_URL,
            params={
                "format": "jsonv2",
                "lat": f"{lat:.6f}",
                "lon": f"{lon:.6f}",
                "zoom": "18",
                "addressdetails": "1",
            },
            headers={"User-Agent": NOMINATIM_USER_AGENT},
            timeout=10.0,
        )
        response.raise_for_status()
        data = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("Nominatim reverse geocoding failed: %s", exc)
        return None

    address = data.get("address") or {}
    city = (
        address.get("city")
        or address.get("town")
        or address.get("village")
        or address.get("municipality")
    )
    road = address.get("road")
    display_name = data.get("display_name")

    cached_at = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    await conn.execute(
        """
        INSERT OR REPLACE INTO geocoding_cache (
            lat_grid, lon_grid, display_name, city, road, raw_json, cached_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            lat_grid,
            lon_grid,
            display_name,
            city,
            road,
            json.dumps(data),
            cached_at,
        ),
    )
    return display_name


async def process_day_locations(
    conn: aiosqlite.Connection,
    local_date: str,
    http_client: httpx.AsyncClient | None = None,
    enable_nominatim: bool = True,
    ongoing_until_utc: datetime | None = None,
) -> list[dict[str, Any]]:
    """Cluster raw GPS points for local_date into location_segments idempotently."""
    async with conn.execute(
        """
        SELECT recorded_at, lat, lon, horizontal_accuracy_m
        FROM raw_gps_points
        WHERE local_date = ?
        ORDER BY recorded_at ASC
        """,
        (local_date,),
    ) as cursor:
        raw_rows = await cursor.fetchall()

    gps_points = [
        GPSPoint(
            recorded_at=row["recorded_at"],
            ts=_parse_iso_utc(row["recorded_at"]),
            lat=float(row["lat"]),
            lon=float(row["lon"]),
            accuracy_m=(
                float(row["horizontal_accuracy_m"])
                if row["horizontal_accuracy_m"] is not None
                else None
            ),
        )
        for row in raw_rows
    ]

    async with conn.execute(
        """
        SELECT id, name, place_type, lat, lon, radius_m, address_text, default_project_id
        FROM known_places
        """
    ) as cursor:
        known_places = [dict(row) for row in await cursor.fetchall()]

    raw_segments = cluster_day_points(gps_points, ongoing_until_utc=ongoing_until_utc)

    created_at = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    await conn.execute("DELETE FROM location_segments WHERE local_date = ?", (local_date,))

    enriched: list[dict[str, Any]] = []
    for seg in raw_segments:
        known_place_id: int | None = None
        known_place_name: str | None = None
        place_type: str | None = None
        default_project_id: int | None = None
        resolved_address: str | None = None

        if seg.segment_type == "stay" and seg.center_lat is not None and seg.center_lon is not None:
            matched = match_known_place(seg.center_lat, seg.center_lon, known_places)
            if matched is not None:
                known_place_id = int(matched["id"])
                known_place_name = matched["name"]
                place_type = matched["place_type"]
                default_project_id = matched["default_project_id"]
                resolved_address = matched["address_text"]
            else:
                resolved_address = await reverse_geocode_cached(
                    conn=conn,
                    lat=seg.center_lat,
                    lon=seg.center_lon,
                    http_client=http_client,
                    enable_nominatim=enable_nominatim,
                )

        cursor = await conn.execute(
            """
            INSERT INTO location_segments (
                local_date, segment_type, started_at, ended_at, duration_minutes,
                center_lat, center_lon, known_place_id, resolved_address, distance_km, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                local_date,
                seg.segment_type,
                seg.started_at,
                seg.ended_at,
                seg.duration_minutes,
                seg.center_lat,
                seg.center_lon,
                known_place_id,
                resolved_address,
                seg.distance_km,
                created_at,
            ),
        )
        enriched.append(
            {
                "id": cursor.lastrowid,
                "local_date": local_date,
                "segment_type": seg.segment_type,
                "started_at": seg.started_at,
                "ended_at": seg.ended_at,
                "duration_minutes": seg.duration_minutes,
                "center_lat": seg.center_lat,
                "center_lon": seg.center_lon,
                "known_place_id": known_place_id,
                "known_place_name": known_place_name,
                "place_type": place_type,
                "default_project_id": default_project_id,
                "resolved_address": resolved_address,
                "distance_km": seg.distance_km,
                "ignore_for_work": place_type == "personal",
            }
        )

    await conn.commit()
    return enriched
