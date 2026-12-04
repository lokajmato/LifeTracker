"""Unit tests for deterministic /inspect HTML audit reports."""

from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from app.db.connection import init_db
from app.services.inspect_report import build_inspect_html_report, resolve_inspect_range


def test_resolve_inspect_range_presets_and_validation() -> None:
    now = datetime(2026, 12, 4, 15, 0, tzinfo=UTC)

    assert resolve_inspect_range(None, now_utc=now) == (
        date(2026, 12, 4),
        date(2026, 12, 4),
        "today",
        "lifetracker_inspect_2026-12-04.html",
    )
    assert resolve_inspect_range("today", now_utc=now)[0:3] == (
        date(2026, 12, 4),
        date(2026, 12, 4),
        "today",
    )
    assert resolve_inspect_range("yesterday", now_utc=now) == (
        date(2026, 12, 3),
        date(2026, 12, 3),
        "yesterday",
        "lifetracker_inspect_2026-12-03.html",
    )
    assert resolve_inspect_range("7d", now_utc=now) == (
        date(2026, 11, 28),
        date(2026, 12, 4),
        "7d",
        "lifetracker_inspect_7d_2026-12-04.html",
    )
    assert resolve_inspect_range("1m", now_utc=now) == (
        date(2026, 11, 5),
        date(2026, 12, 4),
        "1m",
        "lifetracker_inspect_1m_2026-12-04.html",
    )
    assert resolve_inspect_range("2026-11-30", now_utc=now) == (
        date(2026, 11, 30),
        date(2026, 11, 30),
        "2026-11-30",
        "lifetracker_inspect_2026-11-30.html",
    )

    with pytest.raises(ValueError):
        resolve_inspect_range("invalid-range", now_utc=now)


async def test_build_inspect_html_report_escapes_untrusted_and_covers_all_sections(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "inspect.db"
    db = await init_db(str(db_path))
    try:
        now_iso = "2026-12-04T12:00:00+00:00"
        async with db.execute("SELECT id FROM domains WHERE code = 'client_work'") as cur:
            domain_id = int((await cur.fetchone())["id"])

        await db.execute(
            """
            INSERT INTO projects (domain_id, name, client_name, status, created_at, updated_at)
            VALUES (?, 'Fontana Kaliaca', 'Zakaznik A', 'active', ?, ?)
            """,
            (domain_id, now_iso, now_iso),
        )
        async with db.execute("SELECT last_insert_rowid() AS id") as cur:
            project_id = int((await cur.fetchone())["id"])

        await db.execute(
            """
            INSERT INTO work_entries (
                local_date, domain_id, project_id, location_type, device_source,
                duration_minutes, estimation_method, status, notes, created_at, updated_at
            ) VALUES
            ('2026-12-04', ?, ?, 'onsite', 'combined', 240, 'exact_sensor', 'confirmed', 'Zapajanie PLC', ?, ?),
            ('2026-12-02', ?, ?, 'remote', 'laptop-field', 90, 'fuzzy_split', 'draft', 'Rozpracovany test', ?, ?)
            """,
            (domain_id, project_id, now_iso, now_iso, domain_id, project_id, now_iso, now_iso),
        )

        await db.execute(
            """
            INSERT INTO known_places (name, place_type, lat, lon, radius_m, created_at, updated_at)
            VALUES ('Posilnovna', 'personal', 49.20, 19.30, 150, ?, ?)
            """,
            (now_iso, now_iso),
        )
        async with db.execute("SELECT last_insert_rowid() AS id") as cur:
            personal_place_id = int((await cur.fetchone())["id"])

        await db.execute(
            """
            INSERT INTO location_segments (
                local_date, segment_type, started_at, ended_at, duration_minutes,
                center_lat, center_lon, known_place_id, created_at
            ) VALUES (
                '2026-12-04', 'stay', '2026-12-04T10:00:00+00:00', '2026-12-04T11:15:00+00:00',
                75, 49.20, 19.30, ?, ?
            )
            """,
            (personal_place_id, now_iso),
        )

        await db.execute(
            """
            INSERT INTO raw_gps_points (
                device_id, recorded_at, local_date, lat, lon, horizontal_accuracy_m,
                speed_mps, battery_level, motion_json, received_at
            ) VALUES (
                'iphone', '2026-12-04T10:00:00+00:00', '2026-12-04', 49.20, 19.30,
                12.0, -1.0, 0.85, '["stationary"]', ?
            )
            """,
            (now_iso,),
        )

        # Untrusted XSS payload in window_title must be escaped, <30s app omitted,
        # and web query/fragment stripped even on legacy rows.
        await db.execute(
            """
            INSERT INTO raw_pc_events (
                device_id, bucket_type, started_at, duration_seconds, local_date,
                app_name, window_title, url, is_afk, received_at
            ) VALUES
            (
                'laptop-field', 'window', '2026-12-04T08:00:00+00:00', 1800, '2026-12-04',
                'TIA.exe', '<script>alert(1)</script> Projekt', NULL, 0, ?
            ),
            (
                'laptop-field', 'window', '2026-12-04T09:00:00+00:00', 10, '2026-12-04',
                'microapp.exe', 'Quick Popup', NULL, 0, ?
            ),
            (
                'laptop-field', 'web', '2026-12-04T09:05:00+00:00', 180, '2026-12-04',
                'chrome.exe', 'localhost:53997/?code=secret_oauth', 'http://localhost:53997/?code=secret_oauth#tok', 0, ?
            )
            """,
            (now_iso, now_iso, now_iso),
        )

        await db.execute(
            """
            INSERT INTO garmin_metrics_daily (
                calendar_date, sleep_duration_min, sleep_score, body_battery_morning_max,
                body_battery_min, stress_avg, hrv_last_night_avg, hrv_status, resting_hr, steps, updated_at
            ) VALUES ('2026-12-04', 420, 80, 90, 32, 29, 55.0, 'BALANCED', 52, 6500, ?)
            """,
            (now_iso,),
        )
        await db.execute(
            """
            INSERT INTO garmin_raw_daily (calendar_date, endpoint_type, payload_json, fetched_at)
            VALUES (
                '2026-12-04',
                'body_battery',
                '[{"bodyBatteryValuesArray": [[1796397300000, 27]]}]',
                ?
            )
            """,
            (now_iso,),
        )
        await db.commit()

        html_text, stats = await build_inspect_html_report(
            db,
            date(2026, 11, 28),
            date(2026, 12, 4),
            "7d",
            now_utc=datetime(2026, 12, 4, 15, 0, tzinfo=UTC),
            enable_nominatim=False,
        )

        assert "<script>alert(1)</script>" not in html_text
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html_text
        assert "Fontana Kaliaca" in html_text
        assert "confirmed" in html_text
        assert "draft" in html_text
        assert "Posilnovna" in html_text
        assert "personal" in html_text
        assert "TIA.exe" in html_text
        assert "microapp.exe" not in html_text
        assert "-1.0 m/s" not in html_text
        assert "secret_oauth" not in html_text
        assert "http://localhost:53997/" in html_text
        assert "aw-watcher-web" in html_text
        assert "akt. 27 (16:15)" in html_text
        assert stats["work_entries_count"] == 2
        assert stats["confirmed_minutes"] == 240
        assert stats["draft_minutes"] == 90
        assert stats["pc_active_minutes"] == 30.2
        assert stats["garmin_days"] == 1
    finally:
        await db.close()
