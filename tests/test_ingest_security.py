"""Phase 1 tests for SQLite WAL schema, write-only ingest security, and idempotency."""

from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute

from app.config import Settings
from app.db.connection import run_migrations
from app.db.seed import seed_initial_data
from app.main import create_app

IPHONE_TOKEN = "a" * 64
PC_HOME_TOKEN = "b" * 64
LAPTOP_FIELD_TOKEN = "c" * 64


def _make_settings(tmp_path: Path, rate_limit: int = 60) -> Settings:
    return Settings(
        database_path=str(tmp_path / "test_lifetracker.db"),
        ingest_token_iphone=IPHONE_TOKEN,
        ingest_token_pc_home=PC_HOME_TOKEN,
        ingest_token_laptop_field=LAPTOP_FIELD_TOKEN,
        ingest_rate_limit_per_minute=rate_limit,
    )


@pytest.fixture
async def app_with_client(
    tmp_path: Path,
) -> AsyncIterator[tuple[FastAPI, httpx.AsyncClient]]:
    """Provide a FastAPI app with active lifespan and bound AsyncClient."""
    app = create_app(_make_settings(tmp_path))
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield app, client


def _iter_api_routes(routes: list) -> list[APIRoute]:
    """Flatten APIRoute instances across FastAPI included routers."""
    found: list[APIRoute] = []
    for route in routes:
        if isinstance(route, APIRoute):
            found.append(route)
        elif hasattr(route, "original_router"):
            found.extend(_iter_api_routes(route.original_router.routes))
    return found


async def test_health_and_zero_get_data_endpoints(
    app_with_client: tuple[FastAPI, httpx.AsyncClient],
) -> None:
    """GET /health returns ok and is the only GET route exposed."""
    app, client = app_with_client

    resp = await client.get("/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}

    api_routes = _iter_api_routes(app.routes)
    get_paths = sorted(route.path for route in api_routes if "GET" in route.methods)
    assert get_paths == ["/health"]

    assert (await client.get("/docs")).status_code == 404
    assert (await client.get("/openapi.json")).status_code == 404
    assert (await client.get("/ingest/gps")).status_code == 405
    assert (await client.get("/ingest/pc")).status_code == 405


async def test_db_pragmas_seed_idempotency_and_nullable_category(
    app_with_client: tuple[FastAPI, httpx.AsyncClient],
) -> None:
    """Verify WAL mode, foreign keys, idempotent seeding, and nullable category_id."""
    app, _ = app_with_client
    db = app.state.db

    async with db.execute("PRAGMA journal_mode;") as cur:
        mode_row = await cur.fetchone()
    assert mode_row[0].lower() == "wal"

    async with db.execute("PRAGMA foreign_keys;") as cur:
        fk_row = await cur.fetchone()
    assert fk_row[0] == 1

    async with db.execute("SELECT id, code, display_name_sk FROM domains ORDER BY sort_order") as cur:
        domains = await cur.fetchall()
    assert [row["code"] for row in domains] == ["client_work", "personal_projects"]

    async with db.execute("SELECT code FROM work_categories ORDER BY sort_order") as cur:
        cat_codes = [row["code"] for row in await cur.fetchall()]
    assert cat_codes == [
        "montaz_zapajanie",
        "ele_projekcia",
        "it_development",
        "priprava",
        "cesta_presun",
    ]

    # Re-running migrations and seed must be idempotent.
    assert await run_migrations(db) == []
    await seed_initial_data(db)
    async with db.execute("SELECT COUNT(*) FROM domains") as cur:
        assert (await cur.fetchone())[0] == 2
    async with db.execute("SELECT COUNT(*) FROM work_categories") as cur:
        assert (await cur.fetchone())[0] == 5

    # Inserting a work_entry with category_id = NULL must succeed.
    domain_id = domains[0]["id"]
    await db.execute(
        """
        INSERT INTO work_entries (
            local_date, domain_id, project_id, category_id, location_type,
            device_source, duration_minutes, estimation_method, status,
            notes, created_at, updated_at
        ) VALUES (?, ?, NULL, NULL, 'onsite', 'gps', 120, 'fuzzy_split', 'draft',
                  'Zapajanie rozvadzaca', '2026-12-02T20:30:00Z', '2026-12-02T20:30:00Z')
        """,
        ("2026-12-02", domain_id),
    )
    await db.commit()


async def test_ingest_gps_valid_idempotent_and_anti_spoofing(
    app_with_client: tuple[FastAPI, httpx.AsyncClient],
) -> None:
    """Valid Overland GPS batch stores lon/lat properly, deduplicates, and binds iphone."""
    app, client = app_with_client

    # 2026-12-02T23:30:00Z is 2026-12-03T00:30:00+01:00 in Europe/Bratislava.
    payload = {
        "device_id": "pc-home",  # Spoof attempt; must be ignored.
        "locations": [
            {
                "type": "Feature",
                "geometry": {"type": "Point", "coordinates": [19.2994, 49.2098]},
                "properties": {
                    "timestamp": "2026-12-02T23:30:00Z",
                    "horizontal_accuracy": 12.5,
                    "speed": 18.4,
                    "altitude": 468.0,
                    "battery_level": 0.86,
                    "motion": ["driving"],
                    "wifi": "",
                },
            }
        ],
    }

    headers = {"Authorization": f"Bearer {IPHONE_TOKEN}"}
    resp1 = await client.post("/ingest/gps", json=payload, headers=headers)
    assert resp1.status_code == 200
    assert resp1.json() == {"result": "ok"}

    # Re-send same timestamp with +00:00 offset to verify canonical UTC idempotency.
    payload["locations"][0]["properties"]["timestamp"] = "2026-12-02T23:30:00+00:00"
    resp2 = await client.post("/ingest/gps", json=payload, headers=headers)
    assert resp2.status_code == 200
    assert resp2.json() == {"result": "ok"}

    db = app.state.db
    async with db.execute("SELECT * FROM raw_gps_points") as cur:
        rows = await cur.fetchall()
    assert len(rows) == 1
    row = rows[0]
    assert row["device_id"] == "iphone"
    assert row["lon"] == pytest.approx(19.2994)
    assert row["lat"] == pytest.approx(49.2098)
    assert row["local_date"] == "2026-12-03"
    assert row["recorded_at"] == "2026-12-02T23:30:00Z"


async def test_ingest_gps_auth_and_size_bounds(
    app_with_client: tuple[FastAPI, httpx.AsyncClient],
) -> None:
    """GPS endpoint rejects missing/wrong tokens, >2MB payloads, and >2000 locations."""
    _, client = app_with_client
    valid_point = {
        "type": "Feature",
        "geometry": {"type": "Point", "coordinates": [19.3, 49.2]},
        "properties": {"timestamp": "2026-12-02T10:00:00Z"},
    }

    # Missing, wrong, and cross-device token must all fail with generic 401.
    for bad_headers in [
        {},
        {"Authorization": "Bearer wrong-token"},
        {"Authorization": f"Bearer {PC_HOME_TOKEN}"},
    ]:
        resp = await client.post("/ingest/gps", json={"locations": [valid_point]}, headers=bad_headers)
        assert resp.status_code == 401
        assert resp.json() == {"detail": "Unauthorized"}

    # Oversized body (> 2 MB) -> 413
    oversized = b"{" + b" " * (2 * 1024 * 1024 + 10) + b"}"
    resp_413 = await client.post(
        "/ingest/gps",
        content=oversized,
        headers={
            "Authorization": f"Bearer {IPHONE_TOKEN}",
            "Content-Type": "application/json",
        },
    )
    assert resp_413.status_code == 413

    # Array bound > 2000 points -> 422
    too_many = {"locations": [valid_point] * 2001}
    resp_422 = await client.post(
        "/ingest/gps",
        json=too_many,
        headers={"Authorization": f"Bearer {IPHONE_TOKEN}"},
    )
    assert resp_422.status_code == 422


async def test_ingest_pc_valid_idempotent_and_security(
    app_with_client: tuple[FastAPI, httpx.AsyncClient],
) -> None:
    """PC endpoint binds device_id from token, deduplicates retries, and enforces limits."""
    app, client = app_with_client

    batch1 = {
        "events": [
            {
                "bucket_type": "window",
                "started_at": "2026-12-02T14:05:12Z",
                "duration_seconds": 342.5,
                "app_name": "Siemens.Automation.Portal.exe",
                "window_title": "TIA Portal V19 - Kubin_Linka4",
                "url": None,
                "is_afk": False,
            },
            {
                "bucket_type": "web",
                "started_at": "2026-12-02T14:15:00Z",
                "duration_seconds": 120.0,
                "app_name": "chrome.exe",
                "window_title": "FastAPI Docs",
                "url": "https://fastapi.tiangolo.com/",
                "is_afk": False,
            },
        ]
    }
    resp1 = await client.post(
        "/ingest/pc",
        json=batch1,
        headers={"Authorization": f"Bearer {PC_HOME_TOKEN}"},
    )
    assert resp1.status_code == 200
    assert resp1.json() == {"inserted": 2, "skipped_duplicates": 0}

    # Overlapping retry: 1 duplicate + 1 new event.
    batch2 = {
        "events": [
            batch1["events"][0],
            {
                "bucket_type": "afk",
                "started_at": "2026-12-02T14:20:00Z",
                "duration_seconds": 300.0,
                "is_afk": True,
            },
        ]
    }
    resp2 = await client.post(
        "/ingest/pc",
        json=batch2,
        headers={"Authorization": f"Bearer {PC_HOME_TOKEN}"},
    )
    assert resp2.status_code == 200
    assert resp2.json() == {"inserted": 1, "skipped_duplicates": 1}

    # Same window event with a larger duration_seconds must update the stored duration.
    longer_event = dict(batch1["events"][0], duration_seconds=642.0)
    resp_upd = await client.post(
        "/ingest/pc",
        json={"events": [longer_event]},
        headers={"Authorization": f"Bearer {PC_HOME_TOKEN}"},
    )
    assert resp_upd.status_code == 200
    assert resp_upd.json() == {"inserted": 1, "skipped_duplicates": 0}
    async with app.state.db.execute(
        """
        SELECT duration_seconds FROM raw_pc_events
        WHERE device_id = 'pc-home' AND bucket_type = 'window'
          AND started_at = '2026-12-02T14:05:12Z'
        """
    ) as cur:
        assert (await cur.fetchone())["duration_seconds"] == pytest.approx(642.0)

    # laptop-field token must bind device_id='laptop-field' even with spoofed field.
    laptop_batch = {
        "device_id": "pc-home",
        "events": [
            {
                "bucket_type": "window",
                "started_at": "2026-12-02T15:00:00Z",
                "duration_seconds": 60.0,
                "app_name": "Code.exe",
                "window_title": "LifeTracker",
                "is_afk": False,
            }
        ],
    }
    resp3 = await client.post(
        "/ingest/pc",
        json=laptop_batch,
        headers={"Authorization": f"Bearer {LAPTOP_FIELD_TOKEN}"},
    )
    assert resp3.status_code == 200
    assert resp3.json() == {"inserted": 1, "skipped_duplicates": 0}

    db = app.state.db
    async with db.execute("SELECT device_id, COUNT(*) AS cnt FROM raw_pc_events GROUP BY device_id") as cur:
        counts = {row["device_id"]: row["cnt"] for row in await cur.fetchall()}
    assert counts == {"pc-home": 3, "laptop-field": 1}

    # iPhone token must be rejected on /ingest/pc.
    resp_401 = await client.post(
        "/ingest/pc",
        json=laptop_batch,
        headers={"Authorization": f"Bearer {IPHONE_TOKEN}"},
    )
    assert resp_401.status_code == 401
    assert resp_401.json() == {"detail": "Unauthorized"}

    # Oversized body (> 5 MB) -> 413
    oversized = b"{" + b" " * (5 * 1024 * 1024 + 10) + b"}"
    resp_413 = await client.post(
        "/ingest/pc",
        content=oversized,
        headers={
            "Authorization": f"Bearer {PC_HOME_TOKEN}",
            "Content-Type": "application/json",
        },
    )
    assert resp_413.status_code == 413


async def test_unconfigured_empty_tokens_rejected(tmp_path: Path) -> None:
    """Empty configured tokens must never authenticate empty/missing Bearer headers."""
    app = create_app(Settings(database_path=str(tmp_path / "empty_tokens.db")))
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.post(
                "/ingest/pc",
                json={"events": []},
                headers={"Authorization": "Bearer "},
            )
            assert resp.status_code == 401


async def test_ingest_rate_limiting(tmp_path: Path) -> None:
    """Rate limiter returns 429 after exceeding per-minute threshold."""
    app = create_app(_make_settings(tmp_path, rate_limit=3))
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            headers = {"Authorization": f"Bearer {PC_HOME_TOKEN}"}
            for _ in range(3):
                r = await client.post("/ingest/pc", json={"events": []}, headers=headers)
                assert r.status_code == 200
            r4 = await client.post("/ingest/pc", json={"events": []}, headers=headers)
            assert r4.status_code == 429


async def test_ingest_pc_strips_url_query_and_fragment(tmp_path: Path) -> None:
    """Web URLs and URL-like Chrome titles must be stripped of query strings and fragments."""
    app = create_app(_make_settings(tmp_path))
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.post(
                "/ingest/pc",
                json={
                    "events": [
                        {
                            "bucket_type": "web",
                            "started_at": "2026-12-04T15:00:00Z",
                            "duration_seconds": 120.0,
                            "app_name": "chrome.exe",
                            "window_title": "localhost:53997/?state=abc&code=secret123",
                            "url": "http://localhost:53997/?state=abc&code=secret123#frag",
                            "is_afk": False,
                        }
                    ]
                },
                headers={"Authorization": f"Bearer {PC_HOME_TOKEN}"},
            )
            assert resp.status_code == 200
            assert resp.json() == {"inserted": 1, "skipped_duplicates": 0}

            async with app.state.db.execute(
                "SELECT window_title, url FROM raw_pc_events WHERE bucket_type = 'web'"
            ) as cur:
                row = await cur.fetchone()
            assert row["url"] == "http://localhost:53997/"
            assert row["window_title"] == "localhost:53997/"
            assert "secret123" not in row["url"]
            assert "secret123" not in row["window_title"]


async def test_ingest_gps_overland_visit_arrival_and_departure_dates(
    app_with_client: tuple[FastAPI, httpx.AsyncClient],
) -> None:
    """Overland CLVisit payloads extract valid arrival/departure dates and ignore 4001 sentinel."""
    app, client = app_with_client
    payload = {
        "locations": [
            {
                "type": "Feature",
                "geometry": {"type": "Point", "coordinates": [18.41285, 49.12215]},
                "properties": {
                    "timestamp": "2026-12-05T11:20:00Z",
                    "horizontal_accuracy": 20.0,
                    "arrival_date": "2026-12-05T08:39:00Z",
                    "departure_date": "4001-01-01T00:00:00Z",
                },
            },
            {
                "type": "Feature",
                "geometry": {"type": "Point", "coordinates": [18.41285, 49.12215]},
                "properties": {
                    "timestamp": "2026-12-05T11:22:00Z",
                    "horizontal_accuracy": 20.0,
                    "arrival_date": "2026-12-05T08:39:00Z",
                    "departure_date": "2026-12-05T11:15:00Z",
                },
            },
        ]
    }
    resp = await client.post(
        "/ingest/gps",
        json=payload,
        headers={"Authorization": f"Bearer {IPHONE_TOKEN}"},
    )
    assert resp.status_code == 200
    assert resp.json() == {"result": "ok"}

    async with app.state.db.execute(
        "SELECT recorded_at, motion_json FROM raw_gps_points ORDER BY recorded_at ASC"
    ) as cur:
        rows = await cur.fetchall()
    assert [r["recorded_at"] for r in rows] == [
        "2026-12-05T08:39:00Z",
        "2026-12-05T11:15:00Z",
    ]
    assert all(r["motion_json"] == '["stationary", "visit"]' for r in rows)
