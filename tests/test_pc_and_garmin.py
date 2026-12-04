"""Phase 2 unit tests for PC summarizer, Garmin sync, and Windows AW sync client."""

import json
import urllib.error
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from app.db.connection import init_db
from app.services.garmin_sync import GarminSyncClient, extract_daily_metrics
from app.services.pc_summarizer import summarize_day_pc
from clients.windows_aw_sync import aw_sync


async def test_pc_summarizer_per_device_and_late_night(tmp_path: Path) -> None:
    """Aggregate active/AFK/web per device without double-counting web over window."""
    db = await init_db(str(tmp_path / "pc.db"))
    try:
        rows = [
            # pc-home active 30m at 14:00 local (13:00Z in winter CET)
            ("pc-home", "window", "2026-12-02T13:00:00Z", 1800.0, "2026-12-02", "Code.exe", "LifeTracker", None, 0),
            # pc-home Chrome web event during same window (must not add to active_minutes)
            ("pc-home", "web", "2026-12-02T13:05:00Z", 600.0, "2026-12-02", "chrome", "Docs", "https://docs.python.org", 0),
            # pc-home late night 20m at 22:00 CET (21:00Z)
            ("pc-home", "window", "2026-12-02T21:00:00Z", 1200.0, "2026-12-02", "Code.exe", "LifeTracker", None, 0),
            # pc-home AFK 10m
            ("pc-home", "afk", "2026-12-02T13:30:00Z", 600.0, "2026-12-02", None, None, None, 1),
            # laptop-field active 45m
            ("laptop-field", "window", "2026-12-02T09:00:00Z", 2700.0, "2026-12-02", "Siemens.Portal.exe", "Kubin_Linka4", None, 0),
        ]
        await db.executemany(
            """
            INSERT INTO raw_pc_events (
                device_id, bucket_type, started_at, duration_seconds, local_date,
                app_name, window_title, url, is_afk, received_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, '2026-12-02T22:00:00Z')
            """,
            rows,
        )
        await db.commit()

        summary = await summarize_day_pc(db, "2026-12-02")
        assert summary["total_active_minutes"] == pytest.approx(95.0)
        assert summary["total_late_night_minutes"] == pytest.approx(20.0)

        pc_home = summary["devices"]["pc-home"]
        assert pc_home["active_minutes"] == pytest.approx(50.0)
        assert pc_home["afk_minutes"] == pytest.approx(10.0)
        assert pc_home["late_night_minutes"] == pytest.approx(20.0)
        assert pc_home["top_web"][0]["url"] == "https://docs.python.org"

        laptop = summary["devices"]["laptop-field"]
        assert laptop["active_minutes"] == pytest.approx(45.0)
        assert laptop["late_night_minutes"] == pytest.approx(0.0)
    finally:
        await db.close()


async def test_garmin_sync_full_degradation_and_sleep_only_preserve(tmp_path: Path) -> None:
    """GarminSyncClient archives raw JSON, handles 404 gracefully, and preserves metrics."""
    db = await init_db(str(tmp_path / "garmin.db"))
    try:
        # 2026-12-02T06:45:00Z in epoch ms
        wake_ms = int(datetime(2026, 12, 2, 6, 45, 0, tzinfo=UTC).timestamp() * 1000)

        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if path.endswith("/token"):
                assert request.headers["Authorization"] == "ApiKey secret-garmin-key"
                return httpx.Response(200, json={"access_token": "jwt-123", "expires_in": 3600})
            if "dailysummaries" in path:
                return httpx.Response(
                    200,
                    json={
                        "totalSteps": 9450,
                        "restingHeartRate": 54,
                        "moderateIntensityMinutes": 35,
                        "vigorousIntensityMinutes": 15,
                        "bodyBatteryHighestValue": 78,
                        "bodyBatteryLowestValue": 22,
                    },
                )
            if "bodyBattery" in path:
                return httpx.Response(
                    200,
                    json=[{"charged": 58, "drained": 54, "bodyBatteryValuesArray": [[1, 78], [2, 22]]}],
                )
            if "stress" in path:
                return httpx.Response(200, json={"overallStressLevel": 31, "maxStressLevel": 76, "highStressDuration": 1800})
            if "dailySleep" in path:
                return httpx.Response(
                    200,
                    json={
                        "dailySleepDTO": {
                            "sleepTimeSeconds": 26100,
                            "deepSleepSeconds": 4800,
                            "remSleepSeconds": 5400,
                            "sleepEndTimestampGMT": wake_ms,
                            "sleepScores": {"overall": {"value": 81}},
                        }
                    },
                )
            if "hrv" in path:
                return httpx.Response(200, json={"hrvSummary": {"lastNightAvg": 54.5, "status": "BALANCED"}})
            if "spo2" in path:
                return httpx.Response(404, json={"message": "Not enabled"})
            if "activities" in path:
                return httpx.Response(
                    200,
                    json=[{"activityName": "Swimming", "duration": 2400}],
                )
            return httpx.Response(200, json={})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
            garmin = GarminSyncClient(api_key="secret-garmin-key", http_client=http_client)
            res = await garmin.sync_date(db, "2026-12-02")

            assert "sleep" in res["synced_endpoints"]
            assert "spo2" not in res["synced_endpoints"]
            assert res["failed_endpoints"] == []

            # Partial sleep-only sync must NOT wipe stress_avg / steps / body_battery
            sleep_end = await garmin.sync_sleep_only(db, "2026-12-02")
            assert sleep_end == "2026-12-02T06:45:00Z"

        async with db.execute("SELECT * FROM garmin_metrics_daily WHERE calendar_date = '2026-12-02'") as cur:
            row = await cur.fetchone()
        assert row["sleep_duration_min"] == 435
        assert row["sleep_score"] == 81
        assert row["sleep_end_at"] == "2026-12-02T06:45:00Z"
        assert row["body_battery_morning_max"] == 78
        assert row["stress_avg"] == 31
        assert row["hrv_last_night_avg"] == pytest.approx(54.5)
        assert row["steps"] == 9450
        assert row["activities_count"] == 1
        assert "Swimming (40 min)" in row["activities_summary"]
    finally:
        await db.close()


def test_extract_daily_metrics_empty_payloads() -> None:
    """Missing endpoints return None fields cleanly without raising."""
    metrics = extract_daily_metrics("2026-12-02", {})
    assert metrics["calendar_date"] == "2026-12-02"
    assert metrics["sleep_duration_min"] is None
    assert metrics["activities_count"] is None


def test_aw_sync_normalize_merge_and_offline_resilience(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """aw_sync filters <2s noise, merges consecutive identical events, and preserves state offline."""
    t0 = datetime(2026, 12, 2, 10, 0, 0, tzinfo=UTC)
    raw_events = [
        {"timestamp": t0.isoformat(), "duration": 1.2, "data": {"app": "Code.exe", "title": "Short"}},
        {"timestamp": (t0 + timedelta(seconds=2)).isoformat(), "duration": 10.0, "data": {"app": "Code.exe", "title": "LifeTracker"}},
        {"timestamp": (t0 + timedelta(seconds=12)).isoformat(), "duration": 15.0, "data": {"app": "Code.exe", "title": "LifeTracker"}},
    ]
    merged = aw_sync.normalize_and_merge_events("window", raw_events)
    assert len(merged) == 1
    assert merged[0]["duration_seconds"] == pytest.approx(25.0)
    assert merged[0]["app_name"] == "Code.exe"

    config_path = tmp_path / "config.json"
    state_path = tmp_path / "sync_state.json"
    config_path.write_text(
        json.dumps({"endpoint_url": "https://example.invalid/ingest/pc", "token": "tok"}),
        encoding="utf-8",
    )
    initial_cursor = "2026-12-02T09:00:00Z"
    state_path.write_text(
        json.dumps({"buckets": {"aw-watcher-window_PC": initial_cursor}}),
        encoding="utf-8",
    )

    def fake_get(url: str, timeout: float = 10.0):
        if url.endswith("/buckets/"):
            return {"aw-watcher-window_PC": {"id": "aw-watcher-window_PC"}}
        return raw_events

    def failing_post(url: str, payload: dict, token: str, timeout: float = 20.0):
        raise urllib.error.URLError("offline")

    monkeypatch.setattr(aw_sync, "_http_get_json", fake_get)
    monkeypatch.setattr(aw_sync, "_http_post_json", failing_post)

    exit_code = aw_sync.run_sync(config_path=config_path, state_path=state_path)
    assert exit_code == 0

    # Sync cursor must remain unchanged so offline events are retried next cycle
    saved_state = json.loads(state_path.read_text(encoding="utf-8"))
    assert saved_state["buckets"]["aw-watcher-window_PC"] == initial_cursor


async def test_garmin_sync_text_plain_jwt_and_live_payload_shapes(tmp_path: Path) -> None:
    """Support raw text/plain JWT token exchange and live Garmin nested data/values shapes."""
    db = await init_db(str(tmp_path / "garmin_live_shapes.db"))
    try:
        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if path.endswith("/token"):
                return httpx.Response(200, text="eyJhbGciOiJSUzI1NiJ9.e30.sig", headers={"content-type": "text/plain"})
            if "dailysummaries" in path:
                assert "startDate=2026-12-03" in str(request.url)
                return httpx.Response(
                    200,
                    json={
                        "data": [
                            {
                                "calendarDate": "2026-12-03",
                                "restingHeartRate": 56,
                                "moderateIntensityMinutes": 20,
                            }
                        ]
                    },
                )
            if "stress" in path:
                return httpx.Response(
                    200,
                    json=[{"calendarDate": "2026-12-03", "values": {"overallStressLevel": 35, "highStressDuration": 4500}}],
                )
            if "steps" in path:
                return httpx.Response(200, json=[{"calendarDate": "2026-12-03", "totalSteps": 7454}])
            if "dailySleep" in path:
                assert "date=2026-12-03" in str(request.url)
                return httpx.Response(200, json={"sleepTimeSeconds": 18180})
            return httpx.Response(200, json=[])

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
            garmin = GarminSyncClient(api_key="live-key", http_client=http_client)
            res = await garmin.sync_date(db, "2026-12-03")
            assert res["failed_endpoints"] == []
            assert res["metrics"]["stress_avg"] == 35
            assert res["metrics"]["stress_high_min"] == 75
            assert res["metrics"]["steps"] == 7454
            assert res["metrics"]["resting_hr"] == 56
            assert res["metrics"]["sleep_duration_min"] == 303
    finally:
        await db.close()
