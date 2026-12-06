"""Phase 2 unit tests for GPS stay-point clustering, travel detection, and Nominatim cache."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx

from app.db.connection import init_db
from app.services.location_processor import (
    GPSPoint,
    cluster_day_points,
    haversine_meters,
    process_day_locations,
)


def _pt(ts: datetime, lat: float, lon: float, acc: float | None = 10.0) -> GPSPoint:
    return GPSPoint(
        recorded_at=ts.strftime("%Y-%m-%dT%H:%M:%SZ"),
        ts=ts,
        lat=lat,
        lon=lon,
        accuracy_m=acc,
    )


def test_haversine_and_clustering_stays_and_travel() -> None:
    """Cluster stays (>=15m within 150m), filter noisy points, and detect travel."""
    base = datetime(2026, 12, 2, 7, 0, 0, tzinfo=UTC)
    home_lat, home_lon = 49.2230, 18.7394
    kubin_lat, kubin_lon = 49.2098, 19.2994

    points = [
        # Noisy point (> 150m accuracy) must be ignored
        _pt(base, 48.0, 17.0, acc=500.0),
        # Stay 1 at home (20 min)
        _pt(base + timedelta(minutes=1), home_lat, home_lon),
        _pt(base + timedelta(minutes=10), home_lat + 0.0002, home_lon + 0.0002),
        _pt(base + timedelta(minutes=21), home_lat - 0.0001, home_lon),
        # Mid-drive point
        _pt(base + timedelta(minutes=45), 49.2150, 19.0100),
        # Stay 2 in Dolny Kubin (2h)
        _pt(base + timedelta(minutes=65), kubin_lat, kubin_lon),
        _pt(base + timedelta(minutes=120), kubin_lat + 0.0003, kubin_lon),
        _pt(base + timedelta(minutes=185), kubin_lat, kubin_lon - 0.0002),
    ]

    segments = cluster_day_points(points)
    stays = [s for s in segments if s.segment_type == "stay"]
    travels = [s for s in segments if s.segment_type == "travel"]

    assert len(stays) == 2
    assert stays[0].duration_minutes == 20
    assert stays[1].duration_minutes == 120
    assert haversine_meters(stays[0].center_lat or 0, stays[0].center_lon or 0, home_lat, home_lon) < 50

    assert len(travels) == 1
    assert travels[0].duration_minutes == 44
    assert (travels[0].distance_km or 0) > 35.0


async def test_process_day_locations_known_places_personal_and_nominatim_cache(
    tmp_path: Path,
) -> None:
    """Match known_places (flagging personal), cache Nominatim, and rerun idempotently."""
    db = await init_db(str(tmp_path / "loc.db"))
    try:
        # Insert a personal known_place (swimming pool)
        await db.execute(
            """
            INSERT INTO known_places (
                name, place_type, lat, lon, radius_m, address_text, created_at, updated_at
            ) VALUES (?, 'personal', ?, ?, 200, ?, '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z')
            """,
            ("Plavaren Zilina", 49.2190, 18.7480, "Plavaren"),
        )

        # Insert raw GPS points: 20 min at Plavaren + 30 min at an unknown client site
        gps_rows = [
            ("iphone", "2026-12-02T08:00:00Z", "2026-12-02", 49.2190, 18.7480, 10.0, "2026-12-02T08:00:00Z"),
            ("iphone", "2026-12-02T08:20:00Z", "2026-12-02", 49.2191, 18.7481, 10.0, "2026-12-02T08:20:00Z"),
            ("iphone", "2026-12-02T09:00:00Z", "2026-12-02", 49.2098, 19.2994, 12.0, "2026-12-02T09:00:00Z"),
            ("iphone", "2026-12-02T09:30:00Z", "2026-12-02", 49.2099, 19.2995, 12.0, "2026-12-02T09:30:00Z"),
        ]
        await db.executemany(
            """
            INSERT INTO raw_gps_points (
                device_id, recorded_at, local_date, lat, lon, horizontal_accuracy_m, received_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            gps_rows,
        )
        await db.commit()

        nominatim_calls = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal nominatim_calls
            nominatim_calls += 1
            return httpx.Response(
                200,
                json={
                    "display_name": "Priemyselna 12, Dolny Kubin, Slovakia",
                    "address": {"city": "Dolny Kubin", "road": "Priemyselna"},
                },
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            first_run = await process_day_locations(
                db, "2026-12-02", http_client=client, enable_nominatim=True
            )
            # Second run must hit geocoding_cache (0 extra Nominatim HTTP requests)
            second_run = await process_day_locations(
                db, "2026-12-02", http_client=client, enable_nominatim=True
            )

        assert nominatim_calls == 1
        assert len(first_run) == len(second_run) == 3

        stays = [s for s in second_run if s["segment_type"] == "stay"]
        assert stays[0]["known_place_name"] == "Plavaren Zilina"
        assert stays[0]["ignore_for_work"] is True
        assert stays[1]["known_place_name"] is None
        assert stays[1]["ignore_for_work"] is False
        assert stays[1]["resolved_address"] == "Priemyselna 12, Dolny Kubin, Slovakia"

        # DB segments must not duplicate across re-runs
        async with db.execute("SELECT COUNT(*) FROM location_segments WHERE local_date = '2026-12-02'") as cur:
            assert (await cur.fetchone())[0] == 3

        async with db.execute("SELECT raw_json FROM geocoding_cache") as cur:
            cached_row = await cur.fetchone()
        assert json.loads(cached_row["raw_json"])["address"]["city"] == "Dolny Kubin"
    finally:
        await db.close()


def test_cluster_ongoing_stay_with_significant_mode() -> None:
    """When stationary in Significant mode with no departure point yet, ongoing_until_utc closes the stay."""
    from datetime import UTC, datetime

    from app.services.location_processor import GPSPoint, cluster_day_points

    arrived = datetime(2026, 12, 4, 13, 45, 0, tzinfo=UTC)
    pt_after_10m = datetime(2026, 12, 4, 13, 55, 0, tzinfo=UTC)
    now_utc = datetime(2026, 12, 4, 14, 30, 0, tzinfo=UTC)

    pts = [
        GPSPoint("2026-12-04T13:45:00Z", arrived, 49.2295, 19.3052, 20.0),
        GPSPoint("2026-12-04T13:55:00Z", pt_after_10m, 49.2296, 19.3051, 20.0),
    ]
    assert cluster_day_points(pts) == []

    ongoing = cluster_day_points(pts, ongoing_until_utc=now_utc)
    assert len(ongoing) == 1
    assert ongoing[0].segment_type == "stay"
    assert ongoing[0].duration_minutes == 45
    assert ongoing[0].ended_at == "2026-12-04T14:30:00Z"


def test_significant_mode_stay_and_no_fake_driving_stay() -> None:
    """Detect Significant-mode stay closed by departure gap and never turn driving point into stay."""
    pts = [
        # Stay at client site Mokrad (stationary points 13:45..13:56 UTC)
        GPSPoint(
            "2026-12-04T13:45:00Z",
            datetime(2026, 12, 4, 13, 45, 0, tzinfo=UTC),
            49.22940,
            19.30502,
            16.0,
            -1.0,
            ("stationary",),
        ),
        GPSPoint(
            "2026-12-04T13:56:22Z",
            datetime(2026, 12, 4, 13, 56, 22, tzinfo=UTC),
            49.22938,
            19.30507,
            14.0,
            -1.0,
            (),
        ),
        # Departure coarse driving point + Mid-route driving point + Oravsky Podzamok 13 m/s driving
        GPSPoint(
            "2026-12-04T17:23:47Z",
            datetime(2026, 12, 4, 17, 23, 47, tzinfo=UTC),
            49.23362,
            19.32262,
            1414.0,
            -1.0,
            ("driving",),
        ),
        GPSPoint(
            "2026-12-04T17:29:15Z",
            datetime(2026, 12, 4, 17, 29, 15, tzinfo=UTC),
            49.25853,
            19.35364,
            107.0,
            -1.0,
            ("driving",),
        ),
        GPSPoint(
            "2026-12-04T17:34:29Z",
            datetime(2026, 12, 4, 17, 34, 29, tzinfo=UTC),
            49.29458,
            19.35041,
            25.0,
            13.0,
            ("driving",),
        ),
        # Later coarse arrival point in Lokca (8.8 km away)
        GPSPoint(
            "2026-12-04T17:45:34Z",
            datetime(2026, 12, 4, 17, 45, 34, tzinfo=UTC),
            49.36229,
            19.41032,
            4292.0,
            -1.0,
            ("driving",),
        ),
    ]

    segments = cluster_day_points(
        pts, ongoing_until_utc=datetime(2026, 12, 4, 19, 30, 0, tzinfo=UTC)
    )
    stays = [s for s in segments if s.segment_type == "stay"]
    travels = [s for s in segments if s.segment_type == "travel"]

    assert len(stays) == 1
    assert stays[0].started_at == "2026-12-04T13:45:00Z"
    assert stays[0].duration_minutes >= 200
    assert haversine_meters(stays[0].center_lat or 0, stays[0].center_lon or 0, 49.22940, 19.30502) < 50

    assert len(travels) == 1
    assert travels[0].started_at == stays[0].ended_at
    assert travels[0].ended_at == "2026-12-04T17:34:29Z"


def test_single_visit_point_stay_splits_roundtrip_travel() -> None:
    """Detect a single Overland CLVisit stay (speed=None, motions=()) between drives."""
    pts = [
        # Drive from Dolny Kubin to Povazska Bystrica (Danfoss)
        GPSPoint(
            "2026-12-05T07:35:11Z",
            datetime(2026, 12, 5, 7, 35, 11, tzinfo=UTC),
            49.22422,
            19.30427,
            10.0,
            20.0,
            ("driving",),
        ),
        GPSPoint(
            "2026-12-05T08:05:15Z",
            datetime(2026, 12, 5, 8, 5, 15, tzinfo=UTC),
            49.12991,
            18.90914,
            2.0,
            38.0,
            ("driving",),
        ),
        GPSPoint(
            "2026-12-05T08:30:35Z",
            datetime(2026, 12, 5, 8, 30, 35, tzinfo=UTC),
            49.11978,
            18.41369,
            6.0,
            11.0,
            ("driving",),
        ),
        # Single CLVisit point at Danfoss (speed=None, motions=()) followed by 2h37m gap
        GPSPoint(
            "2026-12-05T08:39:11Z",
            datetime(2026, 12, 5, 8, 39, 11, tzinfo=UTC),
            49.12215,
            18.41285,
            25.0,
            None,
            (),
        ),
        # Departure driving point 2h37m later + delayed Visit departure ping
        GPSPoint(
            "2026-12-05T11:16:44Z",
            datetime(2026, 12, 5, 11, 16, 44, tzinfo=UTC),
            49.11674,
            18.41888,
            10.0,
            22.0,
            ("driving",),
        ),
        GPSPoint(
            "2026-12-05T11:16:53Z",
            datetime(2026, 12, 5, 11, 16, 53, tzinfo=UTC),
            49.12238,
            18.41281,
            17.0,
            None,
            (),
        ),
        GPSPoint(
            "2026-12-05T12:26:13Z",
            datetime(2026, 12, 5, 12, 26, 13, tzinfo=UTC),
            49.22930,
            19.30544,
            60.0,
            -1.0,
            ("walking",),
        ),
    ]

    segments = cluster_day_points(pts)
    stays = [s for s in segments if s.segment_type == "stay"]
    travels = [s for s in segments if s.segment_type == "travel"]

    assert len(stays) == 1
    assert stays[0].started_at == "2026-12-05T08:39:11Z"
    assert stays[0].duration_minutes >= 150
    assert haversine_meters(stays[0].center_lat or 0, stays[0].center_lon or 0, 49.12215, 18.41285) < 50

    assert len(travels) == 2
    assert travels[0].ended_at == "2026-12-05T08:39:11Z"
    assert travels[1].started_at == stays[0].ended_at
    assert travels[1].ended_at == "2026-12-05T12:26:13Z"


def test_departure_emitted_clvisit_after_coarse_arrival_and_long_silence() -> None:
    """Infer stay from departure CLVisit + coarse arrival anchor (2026-12-06 DK Fontana trace)."""
    pts = [
        GPSPoint("2026-12-06T07:02:08Z", datetime(2026, 12, 6, 7, 2, 8, tzinfo=UTC), 49.36108, 19.41636, 15.0, None, ("stationary", "visit")),
        GPSPoint("2026-12-06T07:03:13Z", datetime(2026, 12, 6, 7, 3, 13, tzinfo=UTC), 49.36596, 19.40986, 33.0, None, ("driving",)),
        GPSPoint("2026-12-06T07:08:30Z", datetime(2026, 12, 6, 7, 8, 30, tzinfo=UTC), 49.33240, 19.37157, 1887.0, None, ("driving",)),
        GPSPoint("2026-12-06T07:14:58Z", datetime(2026, 12, 6, 7, 14, 58, tzinfo=UTC), 49.29132, 19.34829, 2477.0, None, ("driving",)),
        GPSPoint("2026-12-06T07:19:59Z", datetime(2026, 12, 6, 7, 19, 59, tzinfo=UTC), 49.24194, 19.33871, 1682.0, None, ("driving",)),
        # Coarse arrival anchor at DK Fontana (dropped from valid, kept in all_sorted)
        GPSPoint("2026-12-06T07:25:25Z", datetime(2026, 12, 6, 7, 25, 25, tzinfo=UTC), 49.22852, 19.30351, 1336.0, None, ("walking",)),
        # 9h 47m indoor silence, then CLVisit emitted upon departure
        GPSPoint("2026-12-06T17:12:22Z", datetime(2026, 12, 6, 17, 12, 22, tzinfo=UTC), 49.22944, 19.30486, 27.0, None, ("stationary", "visit")),
        GPSPoint("2026-12-06T17:15:33Z", datetime(2026, 12, 6, 17, 15, 33, tzinfo=UTC), 49.21493, 19.29109, 1414.0, None, ()),
        GPSPoint("2026-12-06T17:20:34Z", datetime(2026, 12, 6, 17, 20, 34, tzinfo=UTC), 49.20322, 19.23044, 5.0, 16.0, ("driving",)),
        GPSPoint("2026-12-06T17:25:35Z", datetime(2026, 12, 6, 17, 25, 35, tzinfo=UTC), 49.18555, 19.17739, 11.0, 20.0, ("driving",)),
        GPSPoint("2026-12-06T17:31:58Z", datetime(2026, 12, 6, 17, 31, 58, tzinfo=UTC), 49.16603, 19.13502, 2021.0, None, ("driving",)),
        GPSPoint("2026-12-06T17:37:58Z", datetime(2026, 12, 6, 17, 37, 58, tzinfo=UTC), 49.14719, 19.09931, 2000.0, None, ("driving", "stationary")),
        GPSPoint("2026-12-06T17:45:15Z", datetime(2026, 12, 6, 17, 45, 15, tzinfo=UTC), 49.10794, 18.96453, 1414.0, None, ("driving",)),
        GPSPoint("2026-12-06T17:57:00Z", datetime(2026, 12, 6, 17, 57, 0, tzinfo=UTC), 49.13653, 18.84890, 2531.0, None, ("driving",)),
        GPSPoint("2026-12-06T18:02:56Z", datetime(2026, 12, 6, 18, 2, 56, tzinfo=UTC), 49.20542, 18.73839, 25.0, None, ("walking",)),
    ]

    segments = cluster_day_points(
        pts, ongoing_until_utc=datetime(2026, 12, 6, 19, 30, 0, tzinfo=UTC)
    )
    stays = [s for s in segments if s.segment_type == "stay"]
    travels = [s for s in segments if s.segment_type == "travel"]

    assert len(stays) == 2
    assert stays[0].started_at == "2026-12-06T07:25:25Z"
    assert stays[0].ended_at == "2026-12-06T17:12:22Z"
    assert stays[0].duration_minutes == 587
    assert haversine_meters(stays[0].center_lat or 0, stays[0].center_lon or 0, 49.22944, 19.30486) < 20

    assert stays[1].started_at == "2026-12-06T18:02:56Z"
    assert stays[1].ended_at == "2026-12-06T19:30:00Z"
    assert stays[1].duration_minutes == 87

    assert len(travels) == 2
    assert travels[0].started_at == "2026-12-06T07:02:08Z"
    assert travels[0].ended_at == "2026-12-06T07:25:25Z"
    assert travels[0].duration_minutes == 23
    assert (travels[0].distance_km or 0) > 15.0

    assert travels[1].started_at == "2026-12-06T17:12:22Z"
    assert travels[1].ended_at == "2026-12-06T18:02:56Z"
    assert travels[1].duration_minutes == 51
    assert (travels[1].distance_km or 0) > 40.0
