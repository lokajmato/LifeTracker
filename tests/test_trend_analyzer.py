"""Phase 2 unit tests for rolling 7-day and 14-day workload & recovery trend analyzer."""

from datetime import date, timedelta
from pathlib import Path

import pytest

from app.db.connection import init_db
from app.services.trend_analyzer import compute_workload_and_recovery_trends


async def test_trend_analyzer_domains_and_burnout_signals(tmp_path: Path) -> None:
    """Compute 7d/14d workload across domains and detect burnout warning signals."""
    db = await init_db(str(tmp_path / "trends.db"))
    try:
        async with db.execute("SELECT id, code FROM domains") as cur:
            domain_ids = {row["code"]: row["id"] for row in await cur.fetchall()}

        as_of = date(2026, 12, 14)

        # Days 0..10 (baseline): 6h client work, high Body Battery (80), low stress (22), 7.5h sleep
        for offset in range(14):
            d = (as_of - timedelta(days=13 - offset)).isoformat()
            is_recent_streak = offset >= 10  # last 4 days: heavy overwork + recovery drop
            if is_recent_streak:
                # 10h client work + 1h personal project = 11h/day
                await db.execute(
                    """
                    INSERT INTO work_entries (
                        local_date, domain_id, location_type, device_source,
                        duration_minutes, estimation_method, status, created_at, updated_at
                    ) VALUES (?, ?, 'onsite', 'gps', 600, 'exact_sensor', 'confirmed', ?, ?)
                    """,
                    (d, domain_ids["client_work"], f"{d}T20:00:00Z", f"{d}T20:00:00Z"),
                )
                await db.execute(
                    """
                    INSERT INTO work_entries (
                        local_date, domain_id, location_type, device_source,
                        duration_minutes, estimation_method, status, created_at, updated_at
                    ) VALUES (?, ?, 'remote', 'pc-home', 60, 'exact_sensor', 'confirmed', ?, ?)
                    """,
                    (d, domain_ids["personal_projects"], f"{d}T21:00:00Z", f"{d}T21:00:00Z"),
                )
                # 45 min late-night PC work (21:30 UTC+1 = 20:30Z)
                await db.execute(
                    """
                    INSERT INTO raw_pc_events (
                        device_id, bucket_type, started_at, duration_seconds, local_date,
                        app_name, window_title, is_afk, received_at
                    ) VALUES ('pc-home', 'window', ?, 2700, ?, 'Code.exe', 'LifeTracker', 0, ?)
                    """,
                    (f"{d}T20:30:00Z", d, f"{d}T21:15:00Z"),
                )
                bb_morning, stress_avg, sleep_min, hrv = 52, 46, 330, 38.0
            else:
                await db.execute(
                    """
                    INSERT INTO work_entries (
                        local_date, domain_id, location_type, device_source,
                        duration_minutes, estimation_method, status, created_at, updated_at
                    ) VALUES (?, ?, 'remote', 'pc-home', 360, 'exact_sensor', 'confirmed', ?, ?)
                    """,
                    (d, domain_ids["client_work"], f"{d}T18:00:00Z", f"{d}T18:00:00Z"),
                )
                bb_morning, stress_avg, sleep_min, hrv = 82, 24, 460, 58.0

            await db.execute(
                """
                INSERT INTO garmin_metrics_daily (
                    calendar_date, sleep_duration_min, body_battery_morning_max,
                    stress_avg, hrv_last_night_avg, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (d, sleep_min, bb_morning, stress_avg, hrv, f"{d}T09:00:00Z"),
            )

        await db.commit()

        result = await compute_workload_and_recovery_trends(db, as_of.isoformat(), days=14)

        w7 = result["window_7d"]
        w14 = result["window_14d"]

        # Last 7 days: 3 baseline days (6h) + 4 overwork days (11h) = 62h
        assert w7["total_work_hours"] == pytest.approx(62.0)
        assert w7["client_work_hours"] == pytest.approx(58.0)
        assert w7["personal_projects_hours"] == pytest.approx(4.0)
        assert w7["onsite_hours"] == pytest.approx(40.0)
        assert w7["remote_hours"] == pytest.approx(22.0)
        assert w7["late_night_pc_days"] == 4

        # 14d: 10 baseline days (6h) + 4 overwork days (11h) = 104h
        assert w14["total_work_hours"] == pytest.approx(104.0)
        assert w14["consecutive_high_workload_days"] == 4
        assert w14["high_workload_days"] == 4

        assert set(result["signals"]) == {
            "consecutive_overwork_streak",
            "body_battery_declining",
            "elevated_stress",
            "sleep_debt",
            "frequent_late_night_pc",
        }
    finally:
        await db.close()
