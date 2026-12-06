"""GPS stay-point clustering, travel detection, and cached OSM Nominatim lookup."""

import asyncio
import json
import logging
import math
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from statistics import median
from typing import Any

import aiosqlite
import httpx

logger = logging.getLogger(__name__)

MAX_ACCURACY_M = 150.0
STAY_RADIUS_M = 150.0
STAY_MIN_DURATION_SECONDS = 15 * 60
STAY_DEPARTURE_GAP_MIN_SECONDS = 20 * 60
DRIVING_SPEED_MIN_MPS = 3.0
DEPARTURE_PROOF_DISTANCE_M = 1500.0
TRAVEL_MIN_DISTANCE_M = 500.0
NOMINATIM_URL = "https://nominatim.openstreetmap.org/reverse"
NOMINATIM_USER_AGENT = "LifeTracker/0.1 (personal self-hosted tracker)"

_EARTH_RADIUS_M = 6_371_000.0
_last_nominatim_call_monotonic: float = 0.0


def _parse_motions(motion_json: str | None) -> tuple[str, ...]:
    if not motion_json:
        return ()
    try:
        parsed = json.loads(motion_json)
        if isinstance(parsed, list):
            return tuple(str(x).strip().lower() for x in parsed if str(x).strip())
    except ValueError:
        pass
    return ()


@dataclass(frozen=True)
class GPSPoint:
    """Normalized raw GPS point for clustering."""

    recorded_at: str
    ts: datetime
    lat: float
    lon: float
    accuracy_m: float | None = None
    speed_mps: float | None = None
    motions: tuple[str, ...] = ()


def _is_driving_point(point: GPSPoint) -> bool:
    if point.speed_mps is not None and point.speed_mps >= DRIVING_SPEED_MIN_MPS:
        return True
    return any(m in {"driving", "automotive"} for m in point.motions)


def _is_visit_or_stationary_point(point: GPSPoint) -> bool:
    if any(m in {"stationary", "visit"} for m in point.motions):
        return True
    return point.speed_mps is None and not point.motions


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


def _build_travel_segment(
    slice_points: list[GPSPoint],
    start_override: tuple[datetime, str] | None = None,
    end_override: tuple[datetime, str] | None = None,
) -> RawSegment | None:
    """Build a travel segment from a non-empty point slice if thresholds are met."""
    if len(slice_points) < 2:
        return None
    start_ts = slice_points[0].ts
    start_iso = slice_points[0].recorded_at
    if start_override is not None and start_override[0] > start_ts:
        start_ts, start_iso = start_override
    end_ts = slice_points[-1].ts
    end_iso = slice_points[-1].recorded_at
    if end_override is not None and end_override[0] < end_ts:
        end_ts, end_iso = end_override
    duration_sec = (end_ts - start_ts).total_seconds()
    if duration_sec < 60:
        return None
    distance_m = _path_distance_meters(slice_points)
    if distance_m <= TRAVEL_MIN_DISTANCE_M:
        return None
    return RawSegment(
        segment_type="travel",
        started_at=start_iso,
        ended_at=end_iso,
        duration_minutes=max(1, round(duration_sec / 60.0)),
        distance_km=round(distance_m / 1000.0, 2),
    )


def cluster_day_points(
    points: list[GPSPoint],
    ongoing_until_utc: datetime | None = None,
) -> list[RawSegment]:
    """Cluster chronological GPS points into stay-points and travel segments."""
    all_sorted = sorted(points, key=lambda p: p.ts)
    valid = [
        p
        for p in all_sorted
        if p.accuracy_m is None or p.accuracy_m <= MAX_ACCURACY_M
    ]

    n = len(valid)
    if n == 0 or (n < 2 and ongoing_until_utc is None):
        return []

    stays_with_bounds: list[tuple[int, int, RawSegment, datetime, datetime]] = []
    i = 0
    while i < n:
        j = i + 1
        while j < n and haversine_meters(valid[i].lat, valid[i].lon, valid[j].lat, valid[j].lon) <= STAY_RADIUS_M:
            j += 1

        end_idx = j - 1
        effective_start_ts = valid[i].ts
        effective_start_iso = valid[i].recorded_at
        effective_end_ts = valid[end_idx].ts
        effective_end_iso = valid[end_idx].recorded_at
        cluster = valid[i:j]
        has_driving = any(_is_driving_point(p) for p in cluster)
        is_ongoing_tail = False

        # Rule A: only close an open tail as an ongoing stay when not driving and not already departed.
        later_departure_exists = any(
            p.ts > valid[end_idx].ts
            and haversine_meters(valid[end_idx].lat, valid[end_idx].lon, p.lat, p.lon)
            > DEPARTURE_PROOF_DISTANCE_M
            for p in all_sorted
        )
        if (
            end_idx == n - 1
            and ongoing_until_utc is not None
            and ongoing_until_utc > valid[end_idx].ts
            and (ongoing_until_utc - valid[i].ts).total_seconds() <= 16 * 3600
            and not has_driving
            and not later_departure_exists
        ):
            effective_end_ts = ongoing_until_utc
            effective_end_iso = ongoing_until_utc.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
            is_ongoing_tail = True

        # Rule B: in iOS Significant mode, stationary/CLVisit stays often emit no new points until departure.
        elif (
            j < n
            and not has_driving
            and (end_idx > i or _is_visit_or_stationary_point(valid[i]))
        ):
            dep_pt = next(
                (
                    p
                    for p in all_sorted
                    if p.ts > valid[end_idx].ts
                    and haversine_meters(valid[end_idx].lat, valid[end_idx].lon, p.lat, p.lon)
                    > max(STAY_RADIUS_M, float(p.accuracy_m or 0.0))
                ),
                valid[j],
            )
            gap_sec = (dep_pt.ts - valid[end_idx].ts).total_seconds()
            if gap_sec >= STAY_DEPARTURE_GAP_MIN_SECONDS:
                dist_m = haversine_meters(
                    valid[end_idx].lat, valid[end_idx].lon, dep_pt.lat, dep_pt.lon
                )
                est_travel_sec = min(gap_sec, max(120.0, dist_m / 10.0))
                inferred_end_ts = dep_pt.ts - timedelta(seconds=est_travel_sec)
                if inferred_end_ts > effective_end_ts:
                    effective_end_ts = inferred_end_ts
                    effective_end_iso = inferred_end_ts.astimezone(UTC).strftime(
                        "%Y-%m-%dT%H:%M:%SZ"
                    )

        # Rule C: iOS CLVisit often emits a single accurate point upon departure after hours of indoor silence.
        if (
            not has_driving
            and (end_idx > i or _is_visit_or_stationary_point(valid[i]))
            and effective_end_ts == valid[end_idx].ts
        ):
            min_start_ts = stays_with_bounds[-1][4] if stays_with_bounds else None
            prev_pt = next(
                (
                    p
                    for p in reversed(all_sorted)
                    if p.ts < valid[i].ts and (min_start_ts is None or p.ts >= min_start_ts)
                ),
                None,
            )
            if prev_pt is not None:
                gap_sec = (valid[i].ts - prev_pt.ts).total_seconds()
                if gap_sec >= STAY_DEPARTURE_GAP_MIN_SECONDS:
                    dist_m = haversine_meters(
                        prev_pt.lat, prev_pt.lon, valid[i].lat, valid[i].lon
                    )
                    same_place_radius = max(STAY_RADIUS_M, float(prev_pt.accuracy_m or 0.0))
                    if dist_m <= same_place_radius:
                        inferred_start_ts = prev_pt.ts
                    else:
                        est_travel_sec = min(gap_sec, max(120.0, dist_m / 10.0))
                        inferred_start_ts = prev_pt.ts + timedelta(seconds=est_travel_sec)
                    if min_start_ts is not None:
                        inferred_start_ts = max(inferred_start_ts, min_start_ts)
                    if (
                        inferred_start_ts < effective_start_ts
                        and (effective_end_ts - inferred_start_ts).total_seconds()
                        >= STAY_MIN_DURATION_SECONDS
                    ):
                        effective_start_ts = inferred_start_ts
                        effective_start_iso = inferred_start_ts.astimezone(UTC).strftime(
                            "%Y-%m-%dT%H:%M:%SZ"
                        )

        duration_sec = (effective_end_ts - effective_start_ts).total_seconds()
        if (
            end_idx > i
            or is_ongoing_tail
            or effective_end_ts > valid[end_idx].ts
            or effective_start_ts < valid[i].ts
        ) and duration_sec >= STAY_MIN_DURATION_SECONDS:
            stay = RawSegment(
                segment_type="stay",
                started_at=effective_start_iso,
                ended_at=effective_end_iso,
                duration_minutes=max(1, round(duration_sec / 60.0)),
                center_lat=float(median([p.lat for p in cluster])),
                center_lon=float(median([p.lon for p in cluster])),
            )
            stays_with_bounds.append(
                (i, end_idx, stay, effective_start_ts, effective_end_ts)
            )
            i = j
        else:
            i += 1

    segments: list[RawSegment] = [stay for _, _, stay, _, _ in stays_with_bounds]

    if not stays_with_bounds:
        travel = _build_travel_segment(valid)
        if travel is not None:
            segments.append(travel)
        return segments

    # Leading travel before first stay
    first_start, _, first_stay, first_stay_start_ts, _ = stays_with_bounds[0]
    if first_start > 0:
        travel = _build_travel_segment(
            valid[0 : first_start + 1],
            end_override=(first_stay_start_ts, first_stay.started_at),
        )
        if travel is not None:
            segments.append(travel)

    # Inter-stay travel segments (including boundary points of adjacent stays)
    for idx in range(len(stays_with_bounds) - 1):
        _, prev_end, prev_stay, _, prev_end_ts = stays_with_bounds[idx]
        next_start, _, next_stay, next_start_ts, _ = stays_with_bounds[idx + 1]
        if next_start > prev_end:
            travel = _build_travel_segment(
                valid[prev_end : next_start + 1],
                start_override=(prev_end_ts, prev_stay.ended_at),
                end_override=(next_start_ts, next_stay.started_at),
            )
            if travel is not None:
                segments.append(travel)

    # Trailing travel after last stay
    _, last_end, last_stay, _, last_end_ts = stays_with_bounds[-1]
    if last_end < n - 1:
        travel = _build_travel_segment(
            valid[last_end:n],
            start_override=(last_end_ts, last_stay.ended_at),
        )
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
        SELECT recorded_at, lat, lon, horizontal_accuracy_m, speed_mps, motion_json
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
            speed_mps=(float(row["speed_mps"]) if row["speed_mps"] is not None else None),
            motions=_parse_motions(row["motion_json"]),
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
