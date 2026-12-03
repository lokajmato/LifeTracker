"""Per-device ActivityWatch event aggregation and late-night PC work tracking."""

from collections import defaultdict
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

import aiosqlite


def _parse_local_hour(started_at: str, tz: ZoneInfo) -> int:
    """Return local hour (0-23) for a UTC ISO-8601 timestamp."""
    dt = datetime.fromisoformat(started_at)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(tz).hour


async def summarize_day_pc(
    conn: aiosqlite.Connection,
    local_date: str,
    tz_name: str = "Europe/Bratislava",
    late_night_hour: int = 21,
) -> dict[str, Any]:
    """Aggregate raw_pc_events per device_id without double-counting web over window."""
    tz = ZoneInfo(tz_name)

    async with conn.execute(
        """
        SELECT device_id, bucket_type, started_at, duration_seconds,
               app_name, window_title, url, is_afk
        FROM raw_pc_events
        WHERE local_date = ?
        ORDER BY started_at ASC
        """,
        (local_date,),
    ) as cursor:
        rows = await cursor.fetchall()

    per_device: dict[str, dict[str, Any]] = {}

    for row in rows:
        device_id = row["device_id"]
        bucket_type = row["bucket_type"]
        duration_sec = float(row["duration_seconds"] or 0.0)
        is_afk = bool(row["is_afk"])

        dev = per_device.setdefault(
            device_id,
            {
                "active_seconds": 0.0,
                "afk_seconds": 0.0,
                "late_night_seconds": 0.0,
                "app_seconds": defaultdict(float),
                "window_seconds": defaultdict(float),
                "web_seconds": defaultdict(float),
            },
        )

        if bucket_type == "window" and not is_afk:
            dev["active_seconds"] += duration_sec

            local_hour = _parse_local_hour(row["started_at"], tz)
            if local_hour >= late_night_hour or local_hour < 4:
                dev["late_night_seconds"] += duration_sec

            app_name = row["app_name"] or "unknown"
            window_title = row["window_title"] or ""
            dev["app_seconds"][app_name] += duration_sec
            dev["window_seconds"][(app_name, window_title)] += duration_sec

        elif bucket_type == "afk" and is_afk:
            dev["afk_seconds"] += duration_sec

        elif bucket_type == "web" and not is_afk:
            url = row["url"] or ""
            title = row["window_title"] or ""
            dev["web_seconds"][(url, title)] += duration_sec

    devices_summary: dict[str, dict[str, Any]] = {}
    total_active_minutes = 0.0
    total_late_night_minutes = 0.0

    for device_id in sorted(per_device):
        dev = per_device[device_id]
        active_min = round(dev["active_seconds"] / 60.0, 1)
        afk_min = round(dev["afk_seconds"] / 60.0, 1)
        late_min = round(dev["late_night_seconds"] / 60.0, 1)

        total_active_minutes += active_min
        total_late_night_minutes += late_min

        top_apps = [
            {"app_name": app_name, "minutes": round(sec / 60.0, 1)}
            for app_name, sec in sorted(
                dev["app_seconds"].items(), key=lambda item: item[1], reverse=True
            )[:8]
        ]
        top_windows = [
            {
                "app_name": app_name,
                "window_title": window_title,
                "minutes": round(sec / 60.0, 1),
            }
            for (app_name, window_title), sec in sorted(
                dev["window_seconds"].items(), key=lambda item: item[1], reverse=True
            )[:10]
        ]
        top_web = [
            {"url": url, "title": title, "minutes": round(sec / 60.0, 1)}
            for (url, title), sec in sorted(
                dev["web_seconds"].items(), key=lambda item: item[1], reverse=True
            )[:8]
        ]

        devices_summary[device_id] = {
            "active_minutes": active_min,
            "afk_minutes": afk_min,
            "late_night_minutes": late_min,
            "top_apps": top_apps,
            "top_windows": top_windows,
            "top_web": top_web,
        }

    return {
        "local_date": local_date,
        "total_active_minutes": round(total_active_minutes, 1),
        "total_late_night_minutes": round(total_late_night_minutes, 1),
        "devices": devices_summary,
    }
