"""Rolling 7-day and 14-day workload & Garmin recovery trend analyzer."""

from datetime import UTC, date, datetime, timedelta
from statistics import mean
from typing import Any
from zoneinfo import ZoneInfo

import aiosqlite


def _avg_or_none(values: list[float]) -> float | None:
    return round(mean(values), 2) if values else None


def _summarize_window(window_days: list[dict[str, Any]]) -> dict[str, Any]:
    """Compute aggregate workload and Garmin recovery metrics over a date slice."""
    total_hours = sum(d["work_hours"] for d in window_days)
    client_hours = sum(d["client_work_hours"] for d in window_days)
    personal_hours = sum(d["personal_projects_hours"] for d in window_days)
    onsite_hours = sum(d["onsite_hours"] for d in window_days)
    remote_hours = sum(d["remote_hours"] for d in window_days)
    travel_hours = sum(d["travel_hours"] for d in window_days)

    high_workload_days = sum(1 for d in window_days if d["work_hours"] >= 10.0)
    late_night_pc_days = sum(1 for d in window_days if d["late_night_pc_minutes"] >= 30.0)

    consecutive_high = 0
    for day in reversed(window_days):
        if day["work_hours"] >= 9.5:
            consecutive_high += 1
        else:
            break

    bb_values = [
        float(d["body_battery_morning_max"])
        for d in window_days
        if d["body_battery_morning_max"] is not None
    ]
    stress_values = [
        float(d["stress_avg"]) for d in window_days if d["stress_avg"] is not None
    ]
    sleep_hours_values = [
        round(float(d["sleep_duration_min"]) / 60.0, 2)
        for d in window_days
        if d["sleep_duration_min"] is not None
    ]
    hrv_values = [
        float(d["hrv_last_night_avg"])
        for d in window_days
        if d["hrv_last_night_avg"] is not None
    ]

    num_days = max(1, len(window_days))
    return {
        "days": len(window_days),
        "total_work_hours": round(total_hours, 2),
        "avg_daily_work_hours": round(total_hours / num_days, 2),
        "client_work_hours": round(client_hours, 2),
        "personal_projects_hours": round(personal_hours, 2),
        "onsite_hours": round(onsite_hours, 2),
        "remote_hours": round(remote_hours, 2),
        "travel_hours": round(travel_hours, 2),
        "high_workload_days": high_workload_days,
        "consecutive_high_workload_days": consecutive_high,
        "late_night_pc_days": late_night_pc_days,
        "avg_body_battery_morning": _avg_or_none(bb_values),
        "avg_stress": _avg_or_none(stress_values),
        "avg_sleep_hours": _avg_or_none(sleep_hours_values),
        "avg_hrv": _avg_or_none(hrv_values),
    }


def _detect_signals(
    daily: list[dict[str, Any]],
    window_7d: dict[str, Any],
    window_14d: dict[str, Any],
) -> list[str]:
    """Identify objective burnout/recovery warning signals from daily series."""
    signals: list[str] = []

    if window_14d["consecutive_high_workload_days"] >= 3:
        signals.append("consecutive_overwork_streak")

    recent_3 = daily[-3:]
    prior = daily[:-3]

    recent_bb = [
        float(d["body_battery_morning_max"])
        for d in recent_3
        if d["body_battery_morning_max"] is not None
    ]
    prior_bb = [
        float(d["body_battery_morning_max"])
        for d in prior
        if d["body_battery_morning_max"] is not None
    ]
    if recent_bb and prior_bb and (mean(prior_bb) - mean(recent_bb)) >= 10.0:
        signals.append("body_battery_declining")

    recent_stress = [float(d["stress_avg"]) for d in recent_3 if d["stress_avg"] is not None]
    baseline_stress = window_14d["avg_stress"]
    if recent_stress and (
        mean(recent_stress) >= 40.0
        or (baseline_stress is not None and mean(recent_stress) - baseline_stress >= 8.0)
    ):
        signals.append("elevated_stress")

    recent_sleep_h = [
        float(d["sleep_duration_min"]) / 60.0
        for d in recent_3
        if d["sleep_duration_min"] is not None
    ]
    if recent_sleep_h and mean(recent_sleep_h) < 6.5:
        signals.append("sleep_debt")

    if window_7d["late_night_pc_days"] >= 3:
        signals.append("frequent_late_night_pc")

    return signals


async def compute_workload_and_recovery_trends(
    conn: aiosqlite.Connection,
    as_of_date: str,
    tz_name: str = "Europe/Bratislava",
    days: int = 14,
) -> dict[str, Any]:
    """Compute rolling 7-day and 14-day workload & Garmin recovery trends."""
    bounded_days = max(1, min(90, days))
    end_d = date.fromisoformat(as_of_date)
    start_d = end_d - timedelta(days=bounded_days - 1)
    start_str = start_d.isoformat()
    tz = ZoneInfo(tz_name)

    day_map: dict[str, dict[str, Any]] = {}
    for offset in range(bounded_days):
        d_str = (start_d + timedelta(days=offset)).isoformat()
        day_map[d_str] = {
            "date": d_str,
            "work_hours": 0.0,
            "client_work_hours": 0.0,
            "personal_projects_hours": 0.0,
            "onsite_hours": 0.0,
            "remote_hours": 0.0,
            "travel_hours": 0.0,
            "late_night_pc_minutes": 0.0,
            "body_battery_morning_max": None,
            "body_battery_min": None,
            "stress_avg": None,
            "sleep_duration_min": None,
            "sleep_score": None,
            "hrv_last_night_avg": None,
        }

    # Work hours across domains (confirmed for history, plus today's drafts)
    async with conn.execute(
        """
        SELECT w.local_date, d.code AS domain_code, w.location_type,
               SUM(w.duration_minutes) AS total_min
        FROM work_entries w
        JOIN domains d ON d.id = w.domain_id
        WHERE w.local_date BETWEEN ? AND ?
          AND (w.status = 'confirmed' OR (w.local_date = ? AND w.status = 'draft'))
        GROUP BY w.local_date, d.code, w.location_type
        """,
        (start_str, as_of_date, as_of_date),
    ) as cursor:
        for row in await cursor.fetchall():
            entry = day_map.get(row["local_date"])
            if entry is None:
                continue
            hours = float(row["total_min"] or 0.0) / 60.0
            entry["work_hours"] += hours
            if row["domain_code"] == "client_work":
                entry["client_work_hours"] += hours
            elif row["domain_code"] == "personal_projects":
                entry["personal_projects_hours"] += hours

            loc = row["location_type"]
            if loc == "onsite":
                entry["onsite_hours"] += hours
            elif loc == "remote":
                entry["remote_hours"] += hours
            elif loc == "travel":
                entry["travel_hours"] += hours

    # Late-night PC usage (>= 21:00 or < 04:00 local)
    async with conn.execute(
        """
        SELECT local_date, started_at, duration_seconds
        FROM raw_pc_events
        WHERE local_date BETWEEN ? AND ?
          AND bucket_type = 'window'
          AND is_afk = 0
        """,
        (start_str, as_of_date),
    ) as cursor:
        for row in await cursor.fetchall():
            entry = day_map.get(row["local_date"])
            if entry is None:
                continue
            dt = datetime.fromisoformat(row["started_at"])
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            hour = dt.astimezone(tz).hour
            if hour >= 21 or hour < 4:
                entry["late_night_pc_minutes"] += float(row["duration_seconds"] or 0.0) / 60.0

    # Garmin metrics
    async with conn.execute(
        """
        SELECT calendar_date, body_battery_morning_max, body_battery_min,
               stress_avg, sleep_duration_min, sleep_score, hrv_last_night_avg
        FROM garmin_metrics_daily
        WHERE calendar_date BETWEEN ? AND ?
        """,
        (start_str, as_of_date),
    ) as cursor:
        for row in await cursor.fetchall():
            entry = day_map.get(row["calendar_date"])
            if entry is None:
                continue
            entry["body_battery_morning_max"] = row["body_battery_morning_max"]
            entry["body_battery_min"] = row["body_battery_min"]
            entry["stress_avg"] = row["stress_avg"]
            entry["sleep_duration_min"] = row["sleep_duration_min"]
            entry["sleep_score"] = row["sleep_score"]
            entry["hrv_last_night_avg"] = row["hrv_last_night_avg"]

    daily: list[dict[str, Any]] = []
    for d_str in sorted(day_map):
        row_data = day_map[d_str]
        for key in (
            "work_hours",
            "client_work_hours",
            "personal_projects_hours",
            "onsite_hours",
            "remote_hours",
            "travel_hours",
        ):
            row_data[key] = round(row_data[key], 2)
        row_data["late_night_pc_minutes"] = round(row_data["late_night_pc_minutes"], 1)
        daily.append(row_data)

    window_7d = _summarize_window(daily[-7:])
    window_14d = _summarize_window(daily[-14:])
    signals = _detect_signals(daily, window_7d, window_14d)

    return {
        "as_of_date": as_of_date,
        "window_7d": window_7d,
        "window_14d": window_14d,
        "signals": signals,
        "daily": daily,
    }
