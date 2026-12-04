"""Deterministic HTML audit report builder for /inspect and Google Drive daily snapshots."""

from __future__ import annotations

import html
import json
import logging
from collections import defaultdict
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import aiosqlite
import httpx

from app.ai.sanitizer import strip_url_query
from app.services.location_processor import process_day_locations
from app.services.pc_summarizer import _parse_local_hour

logger = logging.getLogger(__name__)

MAX_RAW_GPS_ROWS = 150
MAX_TOP_WINDOWS = 25
MAX_TOP_WEB = 20
MAX_TOP_APPS = 12
MIN_DISPLAY_SECONDS = 30.0


def _esc(value: Any) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def _fmt_hm(minutes: float | None) -> str:
    if minutes is None:
        return "—"
    total_min = max(0, round(float(minutes)))
    hours, mins = divmod(total_min, 60)
    if hours <= 0:
        return f"{mins} min"
    if mins == 0:
        return f"{hours} h"
    return f"{hours} h {mins} min"


def _fmt_local_dt(ts_raw: str | None, tz: ZoneInfo, with_date: bool = True) -> str:
    if not ts_raw:
        return "—"
    try:
        dt = datetime.fromisoformat(ts_raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        local_dt = dt.astimezone(tz)
        return local_dt.strftime("%Y-%m-%d %H:%M" if with_date else "%H:%M")
    except ValueError:
        return str(ts_raw)


def _device_label(device_id: str) -> str:
    if device_id == "pc-home":
        return "PC (pc-home)"
    if device_id == "laptop-field":
        return "Laptop (laptop-field)"
    return device_id


def resolve_inspect_range(
    period_arg: str | None,
    tz_name: str = "Europe/Bratislava",
    now_utc: datetime | None = None,
) -> tuple[date, date, str, str]:
    """Resolve /inspect argument into (start_date, end_date, label, filename)."""
    current_utc = now_utc or datetime.now(UTC)
    today = current_utc.astimezone(ZoneInfo(tz_name)).date()
    raw = (period_arg or "").strip().lower()

    if raw in ("", "today", "dnes"):
        return today, today, "today", f"lifetracker_inspect_{today.isoformat()}.html"
    if raw in ("yesterday", "vcera", "včera"):
        yesterday = today - timedelta(days=1)
        return (
            yesterday,
            yesterday,
            "yesterday",
            f"lifetracker_inspect_{yesterday.isoformat()}.html",
        )
    if raw in ("7d", "week", "7"):
        return (
            today - timedelta(days=6),
            today,
            "7d",
            f"lifetracker_inspect_7d_{today.isoformat()}.html",
        )
    if raw in ("1m", "30d", "month"):
        return (
            today - timedelta(days=29),
            today,
            "1m",
            f"lifetracker_inspect_1m_{today.isoformat()}.html",
        )

    parsed = date.fromisoformat(raw)
    return parsed, parsed, parsed.isoformat(), f"lifetracker_inspect_{parsed.isoformat()}.html"


async def _aggregate_pc_range(
    conn: aiosqlite.Connection,
    start_iso: str,
    end_iso: str,
    tz: ZoneInfo,
    late_night_hour: int = 21,
) -> dict[str, Any]:
    async with conn.execute(
        """
        SELECT local_date, device_id, bucket_type, started_at, duration_seconds,
               app_name, window_title, url, is_afk
        FROM raw_pc_events
        WHERE local_date BETWEEN ? AND ?
        ORDER BY started_at ASC
        """,
        (start_iso, end_iso),
    ) as cur:
        rows = await cur.fetchall()

    per_device: dict[str, dict[str, Any]] = {}
    daily_active: dict[tuple[str, str], float] = defaultdict(float)

    for row in rows:
        device_id = str(row["device_id"])
        bucket_type = str(row["bucket_type"])
        duration_sec = float(row["duration_seconds"] or 0.0)
        is_afk = bool(row["is_afk"])
        row_date = str(row["local_date"])

        dev = per_device.setdefault(
            device_id,
            {
                "active_seconds": 0.0,
                "afk_seconds": 0.0,
                "late_night_seconds": 0.0,
                "events_count": 0,
                "app_seconds": defaultdict(float),
                "window_seconds": defaultdict(float),
                "web_seconds": defaultdict(float),
            },
        )
        dev["events_count"] += 1

        if bucket_type == "window" and not is_afk:
            dev["active_seconds"] += duration_sec
            daily_active[(row_date, device_id)] += duration_sec
            local_hour = _parse_local_hour(str(row["started_at"]), tz)
            if local_hour >= late_night_hour or local_hour < 4:
                dev["late_night_seconds"] += duration_sec

            app_name = str(row["app_name"] or "unknown")
            window_title = str(row["window_title"] or "")
            dev["app_seconds"][app_name] += duration_sec
            dev["window_seconds"][(app_name, window_title)] += duration_sec
        elif bucket_type == "afk" and is_afk:
            dev["afk_seconds"] += duration_sec
        elif bucket_type == "web" and not is_afk:
            url = strip_url_query(str(row["url"] or "")) or ""
            title = strip_url_query(str(row["window_title"] or ""), max_len=240) or ""
            dev["web_seconds"][(url, title)] += duration_sec

    devices: dict[str, dict[str, Any]] = {}
    total_active_min = 0.0
    total_late_min = 0.0

    for device_id in sorted(per_device):
        dev = per_device[device_id]
        active_min = round(dev["active_seconds"] / 60.0, 1)
        afk_min = round(dev["afk_seconds"] / 60.0, 1)
        late_min = round(dev["late_night_seconds"] / 60.0, 1)
        total_active_min += active_min
        total_late_min += late_min

        devices[device_id] = {
            "active_minutes": active_min,
            "afk_minutes": afk_min,
            "late_night_minutes": late_min,
            "events_count": dev["events_count"],
            "top_apps": [
                {"app_name": app, "minutes": round(sec / 60.0, 1)}
                for app, sec in sorted(
                    dev["app_seconds"].items(), key=lambda item: item[1], reverse=True
                )
                if sec >= MIN_DISPLAY_SECONDS
            ][:MAX_TOP_APPS],
            "top_windows": [
                {
                    "app_name": app,
                    "window_title": title,
                    "minutes": round(sec / 60.0, 1),
                }
                for (app, title), sec in sorted(
                    dev["window_seconds"].items(), key=lambda item: item[1], reverse=True
                )
                if sec >= MIN_DISPLAY_SECONDS
            ][:MAX_TOP_WINDOWS],
            "top_web": [
                {"url": url, "title": title, "minutes": round(sec / 60.0, 1)}
                for (url, title), sec in sorted(
                    dev["web_seconds"].items(), key=lambda item: item[1], reverse=True
                )
                if sec >= MIN_DISPLAY_SECONDS
            ][:MAX_TOP_WEB],
        }

    daily_rows = [
        {"local_date": d_str, "device_id": dev_id, "minutes": round(sec / 60.0, 1)}
        for (d_str, dev_id), sec in sorted(daily_active.items(), reverse=True)
    ]

    return {
        "total_events": len(rows),
        "total_active_minutes": round(total_active_min, 1),
        "total_late_night_minutes": round(total_late_min, 1),
        "devices": devices,
        "daily_rows": daily_rows,
    }


def _parse_motion_labels(motion_json: str | None) -> str:
    if not motion_json:
        return "—"
    try:
        parsed = json.loads(motion_json)
        if isinstance(parsed, list):
            return ", ".join(str(x) for x in parsed) or "—"
        return str(parsed)
    except ValueError:
        return str(motion_json)


async def build_inspect_html_report(
    conn: aiosqlite.Connection,
    start_date: date,
    end_date: date,
    period_label: str,
    tz_name: str = "Europe/Bratislava",
    now_utc: datetime | None = None,
    enable_nominatim: bool = True,
) -> tuple[str, dict[str, Any]]:
    """Build a self-contained deterministic HTML audit report directly from SQLite."""
    current_utc = now_utc or datetime.now(UTC)
    tz = ZoneInfo(tz_name)
    today = current_utc.astimezone(tz).date()
    start_iso = start_date.isoformat()
    end_iso = end_date.isoformat()
    is_multi_day = start_date != end_date

    if start_date <= today <= end_date:
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                await process_day_locations(
                    conn,
                    today.isoformat(),
                    http_client=client,
                    enable_nominatim=enable_nominatim,
                    ongoing_until_utc=current_utc,
                )
            await conn.commit()
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("Failed to refresh today location segments for inspect: %s", exc)

    # 1. Work entries (confirmed + draft)
    async with conn.execute(
        """
        SELECT
            we.id,
            we.local_date,
            d.code AS domain_code,
            d.display_name_sk AS domain_name_sk,
            COALESCE(p.name, 'Nepriradený') AS project_name,
            COALESCE(wc.display_name_sk, wc.code, '—') AS category_name,
            we.location_type,
            we.device_source,
            we.duration_minutes,
            we.estimation_method,
            we.status,
            COALESCE(we.notes, '') AS notes,
            we.exported_to_gdrive_at
        FROM work_entries we
        JOIN domains d ON d.id = we.domain_id
        LEFT JOIN projects p ON p.id = we.project_id
        LEFT JOIN work_categories wc ON wc.id = we.category_id
        WHERE we.local_date BETWEEN ? AND ?
        ORDER BY we.local_date DESC, we.id ASC
        """,
        (start_iso, end_iso),
    ) as cur:
        work_entries = [dict(r) for r in await cur.fetchall()]

    confirmed_minutes = sum(
        int(w["duration_minutes"]) for w in work_entries if w["status"] == "confirmed"
    )
    draft_minutes = sum(int(w["duration_minutes"]) for w in work_entries if w["status"] != "confirmed")

    # 2. Location segments (stays + travel, including personal clearly tagged)
    async with conn.execute(
        """
        SELECT
            ls.local_date,
            ls.segment_type,
            ls.started_at,
            ls.ended_at,
            ls.duration_minutes,
            ls.center_lat,
            ls.center_lon,
            ls.distance_km,
            COALESCE(kp.name, ls.resolved_address, 'Neznáma lokalita') AS place_label,
            COALESCE(kp.place_type, 'unclassified') AS place_type
        FROM location_segments ls
        LEFT JOIN known_places kp ON kp.id = ls.known_place_id
        WHERE ls.local_date BETWEEN ? AND ?
        ORDER BY ls.started_at DESC
        """,
        (start_iso, end_iso),
    ) as cur:
        location_segments = [dict(r) for r in await cur.fetchall()]

    # 3. Raw GPS points
    async with conn.execute(
        """
        SELECT COUNT(*) AS cnt
        FROM raw_gps_points
        WHERE local_date BETWEEN ? AND ?
        """,
        (start_iso, end_iso),
    ) as cur:
        gps_points_total = int((await cur.fetchone())["cnt"])

    async with conn.execute(
        """
        SELECT recorded_at, local_date, lat, lon, horizontal_accuracy_m,
               speed_mps, battery_level, motion_json, wifi_ssid
        FROM raw_gps_points
        WHERE local_date BETWEEN ? AND ?
        ORDER BY recorded_at DESC
        LIMIT ?
        """,
        (start_iso, end_iso, MAX_RAW_GPS_ROWS),
    ) as cur:
        raw_gps_rows = [dict(r) for r in await cur.fetchall()]

    # 4. PC ActivityWatch events
    pc_summary = await _aggregate_pc_range(conn, start_iso, end_iso, tz)

    # 5. Garmin daily metrics + raw endpoint counts + latest Body Battery
    async with conn.execute(
        """
        SELECT calendar_date, endpoint_type, payload_json
        FROM garmin_raw_daily
        WHERE calendar_date BETWEEN ? AND ?
        """,
        (start_iso, end_iso),
    ) as cur:
        garmin_raw_rows = await cur.fetchall()

    garmin_ep_counts: dict[str, int] = defaultdict(int)
    latest_bb_by_date: dict[str, tuple[int, str]] = {}
    for raw_row in garmin_raw_rows:
        cal_date = str(raw_row["calendar_date"])
        garmin_ep_counts[cal_date] += 1
        if raw_row["endpoint_type"] == "body_battery":
            try:
                bb_payload = json.loads(raw_row["payload_json"])
            except ValueError:
                continue
            item = bb_payload[0] if isinstance(bb_payload, list) and bb_payload else bb_payload
            values = item.get("bodyBatteryValuesArray") if isinstance(item, dict) else None
            if not isinstance(values, list):
                continue
            for entry in reversed(values):
                ts_val: Any = None
                lvl_val: Any = None
                if isinstance(entry, (list, tuple)) and len(entry) >= 2:
                    ts_val, lvl_val = entry[0], entry[1]
                elif isinstance(entry, dict):
                    ts_val, lvl_val = entry.get("timestamp"), entry.get("value")
                if lvl_val is None:
                    continue
                try:
                    level = round(float(lvl_val))
                except (TypeError, ValueError):
                    continue
                hh_mm = "—"
                if isinstance(ts_val, (int, float)) and not isinstance(ts_val, bool):
                    secs = ts_val / 1000.0 if ts_val > 1e11 else float(ts_val)
                    hh_mm = datetime.fromtimestamp(secs, tz=UTC).astimezone(tz).strftime("%H:%M")
                latest_bb_by_date[cal_date] = (level, hh_mm)
                break

    async with conn.execute(
        """
        SELECT calendar_date, sleep_duration_min, sleep_score, deep_sleep_min, rem_sleep_min,
               sleep_end_at, body_battery_morning_max, body_battery_min,
               body_battery_charged, body_battery_drained, stress_avg, stress_max,
               stress_high_min, hrv_last_night_avg, hrv_status, resting_hr, steps, active_minutes
        FROM garmin_metrics_daily
        WHERE calendar_date BETWEEN ? AND ?
        ORDER BY calendar_date DESC
        """,
        (start_iso, end_iso),
    ) as cur:
        garmin_rows = [dict(r) for r in await cur.fetchall()]

    # 6. Daily reviews & reference memory tables
    async with conn.execute(
        """
        SELECT local_date, status, ai_summary_text, ai_pace_note,
               morning_followup_sent_at, confirmed_at, exported_to_gdrive_at
        FROM daily_reviews
        WHERE local_date BETWEEN ? AND ?
        ORDER BY local_date DESC
        """,
        (start_iso, end_iso),
    ) as cur:
        review_rows = [dict(r) for r in await cur.fetchall()]

    async with conn.execute(
        """
        SELECT p.name, COALESCE(p.client_name, '—') AS client_name,
               d.display_name_sk AS domain_name, p.status
        FROM projects p
        JOIN domains d ON d.id = p.domain_id
        ORDER BY p.name ASC
        """
    ) as cur:
        project_rows = [dict(r) for r in await cur.fetchall()]

    async with conn.execute(
        """
        SELECT kp.name, kp.place_type, kp.radius_m,
               COALESCE(p.name, '—') AS default_project
        FROM known_places kp
        LEFT JOIN projects p ON p.id = kp.default_project_id
        ORDER BY kp.name ASC
        """
    ) as cur:
        known_place_rows = [dict(r) for r in await cur.fetchall()]

    async with conn.execute(
        """
        SELECT code, display_name_sk, is_work
        FROM work_categories
        ORDER BY sort_order ASC, display_name_sk ASC
        """
    ) as cur:
        category_rows = [dict(r) for r in await cur.fetchall()]

    # 7. Overall DB table row counts & sync health
    table_names = [
        "raw_gps_points",
        "raw_pc_events",
        "garmin_raw_daily",
        "garmin_metrics_daily",
        "location_segments",
        "work_entries",
        "daily_reviews",
        "projects",
        "known_places",
        "work_categories",
    ]
    db_counts: list[tuple[str, int]] = []
    for tbl in table_names:
        async with conn.execute(f"SELECT COUNT(*) AS cnt FROM {tbl}") as cur:
            db_counts.append((tbl, int((await cur.fetchone())["cnt"])))

    async with conn.execute("SELECT MAX(received_at) AS ts FROM raw_gps_points") as cur:
        last_gps_ts = (await cur.fetchone())["ts"]
    async with conn.execute(
        "SELECT device_id, MAX(received_at) AS ts FROM raw_pc_events GROUP BY device_id"
    ) as cur:
        last_pc_map = {str(r["device_id"]): r["ts"] for r in await cur.fetchall()}
    async with conn.execute("SELECT MAX(fetched_at) AS ts FROM garmin_raw_daily") as cur:
        last_garmin_ts = (await cur.fetchone())["ts"]
    async with conn.execute(
        """
        SELECT MAX(ts) AS ts FROM (
            SELECT MAX(exported_to_gdrive_at) AS ts FROM daily_reviews
            UNION ALL
            SELECT MAX(exported_to_gdrive_at) AS ts FROM work_entries
        )
        """
    ) as cur:
        last_gdrive_ts = (await cur.fetchone())["ts"]

    generated_str = current_utc.astimezone(tz).strftime("%Y-%m-%d %H:%M:%S %Z")
    range_title = start_iso if start_iso == end_iso else f"{start_iso} → {end_iso}"

    parts: list[str] = [
        "<!DOCTYPE html>",
        '<html lang="sk">',
        "<head>",
        '<meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        f"<title>LifeTracker Inspect — {_esc(period_label)} ({_esc(range_title)})</title>",
        "<style>",
        """
        :root {
            --bg: #0f172a;
            --surface: #1e293b;
            --surface-alt: #0b1220;
            --border: #334155;
            --text: #e2e8f0;
            --muted: #94a3b8;
            --accent: #38bdf8;
            --green: #22c55e;
            --amber: #f59e0b;
            --purple: #a855f7;
            --red: #ef4444;
        }
        * { box-sizing: border-box; }
        body {
            margin: 0;
            padding: 20px;
            font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
            background: var(--bg);
            color: var(--text);
            line-height: 1.5;
            font-size: 14px;
        }
        .container { max-width: 1180px; margin: 0 auto; }
        header {
            background: var(--surface);
            border: 1px solid var(--border);
            border-radius: 12px;
            padding: 18px 20px;
            margin-bottom: 18px;
        }
        h1 { margin: 0 0 6px 0; font-size: 20px; color: #fff; }
        .subtitle { color: var(--muted); font-size: 13px; }
        .kpi-grid {
            display: grid;
            grid-template-columns: repeat(auto-fit, minmax(175px, 1fr));
            gap: 12px;
            margin-bottom: 18px;
        }
        .kpi {
            background: var(--surface);
            border: 1px solid var(--border);
            border-radius: 10px;
            padding: 12px 14px;
        }
        .kpi-label { color: var(--muted); font-size: 12px; }
        .kpi-value { font-size: 20px; font-weight: 700; color: #fff; margin-top: 4px; }
        .kpi-sub { font-size: 12px; color: var(--muted); margin-top: 2px; }
        section {
            background: var(--surface);
            border: 1px solid var(--border);
            border-radius: 12px;
            padding: 16px 18px;
            margin-bottom: 18px;
        }
        h2 {
            margin: 0 0 12px 0;
            font-size: 16px;
            color: var(--accent);
            border-bottom: 1px solid var(--border);
            padding-bottom: 8px;
        }
        h3 { margin: 14px 0 8px 0; font-size: 14px; color: #f8fafc; }
        .table-wrap { overflow-x: auto; }
        table {
            width: 100%;
            border-collapse: collapse;
            font-size: 13px;
        }
        th, td {
            text-align: left;
            padding: 8px 10px;
            border-bottom: 1px solid var(--border);
            vertical-align: top;
        }
        th { color: var(--muted); font-weight: 600; white-space: nowrap; }
        tr:hover td { background: rgba(255, 255, 255, 0.02); }
        .num { text-align: right; font-variant-numeric: tabular-nums; white-space: nowrap; }
        .mono { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 12px; }
        .badge {
            display: inline-block;
            padding: 2px 7px;
            border-radius: 999px;
            font-size: 11px;
            font-weight: 600;
            white-space: nowrap;
        }
        .badge-confirmed, .badge-exported { background: rgba(34,197,94,0.18); color: #86efac; }
        .badge-draft, .badge-awaiting_reply, .badge-draft_proposed {
            background: rgba(245,158,11,0.18); color: #fcd34d;
        }
        .badge-personal { background: rgba(168,85,247,0.2); color: #d8b4fe; }
        .badge-client_site, .badge-stay { background: rgba(56,189,248,0.18); color: #7dd3fc; }
        .badge-travel { background: rgba(245,158,11,0.18); color: #fde68a; }
        .badge-other { background: rgba(148,163,184,0.18); color: #cbd5e1; }
        .empty { color: var(--muted); font-style: italic; margin: 6px 0; }
        details {
            margin-top: 10px;
            background: var(--surface-alt);
            border: 1px solid var(--border);
            border-radius: 8px;
            padding: 8px 12px;
        }
        summary { cursor: pointer; font-weight: 600; color: #cbd5e1; }
        .device-card {
            background: var(--surface-alt);
            border: 1px solid var(--border);
            border-radius: 10px;
            padding: 12px 14px;
            margin-bottom: 12px;
        }
        .pill-row { display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 8px; }
        .pill {
            background: var(--surface);
            border: 1px solid var(--border);
            border-radius: 6px;
            padding: 4px 8px;
            font-size: 12px;
        }
        """,
        "</style>",
        "</head>",
        "<body>",
        '<div class="container">',
        "<header>",
        f"<h1>LifeTracker Inspect — {_esc(period_label)} ({_esc(range_title)})</h1>",
        (
            f'<div class="subtitle">Vygenerované strojom priamo zo SQLite (bez AI) • '
            f"{_esc(generated_str)} • Časové pásmo: {_esc(tz_name)}</div>"
        ),
        "</header>",
        '<div class="kpi-grid">',
        f'<div class="kpi"><div class="kpi-label">Potvrdená práca</div><div class="kpi-value">{_esc(_fmt_hm(confirmed_minutes))}</div><div class="kpi-sub">Návrhy (draft): {_esc(_fmt_hm(draft_minutes))}</div></div>',
        f'<div class="kpi"><div class="kpi-label">PC + Laptop aktívne</div><div class="kpi-value">{_esc(_fmt_hm(pc_summary["total_active_minutes"]))}</div><div class="kpi-sub">Po 21:00: {_esc(_fmt_hm(pc_summary["total_late_night_minutes"]))}</div></div>',
        f'<div class="kpi"><div class="kpi-label">GPS segmenty / body</div><div class="kpi-value">{len(location_segments)} seg.</div><div class="kpi-sub">Surové body: {gps_points_total}</div></div>',
        f'<div class="kpi"><div class="kpi-label">Garmin dni</div><div class="kpi-value">{len(garmin_rows)}</div><div class="kpi-sub">Denné reviews: {len(review_rows)}</div></div>',
        f'<div class="kpi"><div class="kpi-label">Naučená pamäť</div><div class="kpi-value">{len(project_rows)} proj.</div><div class="kpi-sub">Miesta: {len(known_place_rows)} • Kategórie: {len(category_rows)}</div></div>',
        "</div>",
    ]

    # Section 1: Work Entries
    parts.append("<section><h2>1. Pracovné záznamy (work_entries)</h2>")
    if work_entries:
        parts.append(
            '<div class="table-wrap"><table><thead><tr>'
            "<th>Dátum</th><th>Stav</th><th>Doména</th><th>Projekt</th><th>Kategória</th>"
            "<th>Lokalita</th><th>Zariadenie</th><th class='num'>Čas</th>"
            "<th>Metóda</th><th>Poznámka</th><th>GDrive export</th>"
            "</tr></thead><tbody>"
        )
        for w in work_entries:
            status_cls = "badge-confirmed" if w["status"] == "confirmed" else "badge-draft"
            parts.append(
                "<tr>"
                f"<td class='mono'>{_esc(w['local_date'])}</td>"
                f"<td><span class='badge {status_cls}'>{_esc(w['status'])}</span></td>"
                f"<td>{_esc(w['domain_name_sk'])}</td>"
                f"<td>{_esc(w['project_name'])}</td>"
                f"<td>{_esc(w['category_name'])}</td>"
                f"<td>{_esc(w['location_type'])}</td>"
                f"<td>{_esc(w['device_source'])}</td>"
                f"<td class='num'>{_esc(_fmt_hm(w['duration_minutes']))}</td>"
                f"<td class='mono'>{_esc(w['estimation_method'])}</td>"
                f"<td>{_esc(w['notes'] or '—')}</td>"
                f"<td class='mono'>{_esc(_fmt_local_dt(w['exported_to_gdrive_at'], tz))}</td>"
                "</tr>"
            )
        parts.append("</tbody></table></div>")
    else:
        parts.append('<p class="empty">Za zvolené obdobie zatiaľ nie sú uložené žiadne pracovné záznamy.</p>')
    parts.append("</section>")

    # Section 2: Location segments & raw GPS
    parts.append("<section><h2>2. Poloha a presuny (iPhone Overland GPS)</h2>")
    if location_segments:
        parts.append(
            '<div class="table-wrap"><table><thead><tr>'
            "<th>Dátum</th><th>Typ</th><th>Od – Do</th><th class='num'>Trvanie</th>"
            "<th>Miesto / Adresa</th><th>Klasifikácia</th><th class='num'>Vzdialenosť</th>"
            "</tr></thead><tbody>"
        )
        for seg in location_segments:
            t_range = (
                f"{_fmt_local_dt(seg['started_at'], tz, with_date=False)} – "
                f"{_fmt_local_dt(seg['ended_at'], tz, with_date=False)}"
            )
            seg_cls = "badge-travel" if seg["segment_type"] == "travel" else "badge-stay"
            pt = str(seg["place_type"])
            pt_cls = (
                "badge-personal"
                if pt == "personal"
                else ("badge-client_site" if pt in ("client_site", "office", "home") else "badge-other")
            )
            dist_str = f"{seg['distance_km']:.1f} km" if seg["distance_km"] is not None else "—"
            parts.append(
                "<tr>"
                f"<td class='mono'>{_esc(seg['local_date'])}</td>"
                f"<td><span class='badge {seg_cls}'>{_esc(seg['segment_type'])}</span></td>"
                f"<td class='mono'>{_esc(t_range)}</td>"
                f"<td class='num'>{_esc(_fmt_hm(seg['duration_minutes']))}</td>"
                f"<td>{_esc(seg['place_label'])}</td>"
                f"<td><span class='badge {pt_cls}'>{_esc(pt)}</span></td>"
                f"<td class='num'>{_esc(dist_str)}</td>"
                "</tr>"
            )
        parts.append("</tbody></table></div>")
    else:
        parts.append('<p class="empty">Za zvolené obdobie zatiaľ nie sú žiadne vypočítané GPS segmenty.</p>')

    parts.append(
        f"<details><summary>Surové GPS body (zobrazených {len(raw_gps_rows)} z {gps_points_total})</summary>"
    )
    if raw_gps_rows:
        parts.append(
            '<div class="table-wrap"><table><thead><tr>'
            "<th>Čas</th><th>Súradnice</th><th class='num'>Presnosť</th>"
            "<th class='num'>Rýchlosť</th><th class='num'>Batéria</th><th>Pohyb</th><th>Wi-Fi</th>"
            "</tr></thead><tbody>"
        )
        for gp in raw_gps_rows:
            acc = f"{gp['horizontal_accuracy_m']:.0f} m" if gp["horizontal_accuracy_m"] is not None else "—"
            speed_val = gp["speed_mps"]
            spd = (
                f"{float(speed_val):.1f} m/s"
                if speed_val is not None and float(speed_val) >= 0
                else "—"
            )
            bat = (
                f"{round(float(gp['battery_level']) * 100)}%"
                if gp["battery_level"] is not None
                else "—"
            )
            parts.append(
                "<tr>"
                f"<td class='mono'>{_esc(_fmt_local_dt(gp['recorded_at'], tz))}</td>"
                f"<td class='mono'>{gp['lat']:.5f}, {gp['lon']:.5f}</td>"
                f"<td class='num'>{_esc(acc)}</td>"
                f"<td class='num'>{_esc(spd)}</td>"
                f"<td class='num'>{_esc(bat)}</td>"
                f"<td>{_esc(_parse_motion_labels(gp['motion_json']))}</td>"
                f"<td>{_esc(gp['wifi_ssid'] or '—')}</td>"
                "</tr>"
            )
        parts.append("</tbody></table></div>")
    else:
        parts.append('<p class="empty">Žiadne surové GPS body.</p>')
    parts.append("</details></section>")

    # Section 3: PC & Laptop ActivityWatch
    parts.append("<section><h2>3. Aktivita na PC a Laptope (ActivityWatch)</h2>")
    if pc_summary["devices"]:
        if is_multi_day and pc_summary["daily_rows"]:
            parts.append("<h3>Aktívny čas po dňoch</h3><div class='table-wrap'><table><thead><tr>"
                         "<th>Dátum</th><th>Zariadenie</th><th class='num'>Aktívny čas</th></tr></thead><tbody>")
            for dr in pc_summary["daily_rows"]:
                parts.append(
                    f"<tr><td class='mono'>{_esc(dr['local_date'])}</td>"
                    f"<td>{_esc(_device_label(dr['device_id']))}</td>"
                    f"<td class='num'>{_esc(_fmt_hm(dr['minutes']))}</td></tr>"
                )
            parts.append("</tbody></table></div>")

        for dev_id, info in pc_summary["devices"].items():
            parts.append(f"<div class='device-card'><h3>{_esc(_device_label(dev_id))}</h3>")
            parts.append(
                "<div class='pill-row'>"
                f"<span class='pill'>Aktívny čas: <b>{_esc(_fmt_hm(info['active_minutes']))}</b></span>"
                f"<span class='pill'>AFK: <b>{_esc(_fmt_hm(info['afk_minutes']))}</b></span>"
                f"<span class='pill'>Po 21:00: <b>{_esc(_fmt_hm(info['late_night_minutes']))}</b></span>"
                f"<span class='pill'>Udalostí v DB: <b>{info['events_count']}</b></span>"
                "</div>"
            )
            if info["top_apps"]:
                parts.append(
                    "<table><thead><tr><th>Top aplikácie</th><th class='num'>Čas</th></tr></thead><tbody>"
                )
                for app_item in info["top_apps"]:
                    parts.append(
                        f"<tr><td class='mono'>{_esc(app_item['app_name'])}</td>"
                        f"<td class='num'>{_esc(_fmt_hm(app_item['minutes']))}</td></tr>"
                    )
                parts.append("</tbody></table>")
            if info["top_windows"]:
                parts.append(
                    "<details><summary>Konkrétne okná (top "
                    f"{len(info['top_windows'])})</summary><div class='table-wrap'><table>"
                    "<thead><tr><th>Aplikácia</th><th>Titulok okna</th><th class='num'>Čas</th></tr></thead><tbody>"
                )
                for win in info["top_windows"]:
                    parts.append(
                        f"<tr><td class='mono'>{_esc(win['app_name'])}</td>"
                        f"<td>{_esc(win['window_title'] or '—')}</td>"
                        f"<td class='num'>{_esc(_fmt_hm(win['minutes']))}</td></tr>"
                    )
                parts.append("</tbody></table></div></details>")
            if info["top_web"]:
                parts.append(
                    "<details><summary>Web aktivita (top "
                    f"{len(info['top_web'])})</summary>"
                    "<p class='empty' style='margin: 6px 0 10px 0;'>"
                    "Poznámka: Rozšírenie aw-watcher-web meria čas otvoreného aktívneho tabu "
                    "v Chrome aj vtedy, keď je prehliadač na pozadí — tento čas sa "
                    "nepripočítava k celkovému aktívnemu času PC/Laptopu."
                    "</p><div class='table-wrap'><table>"
                    "<thead><tr><th>URL</th><th>Názov stránky</th><th class='num'>Čas</th></tr></thead><tbody>"
                )
                for web in info["top_web"]:
                    parts.append(
                        f"<tr><td class='mono'>{_esc(web['url'] or '—')}</td>"
                        f"<td>{_esc(web['title'] or '—')}</td>"
                        f"<td class='num'>{_esc(_fmt_hm(web['minutes']))}</td></tr>"
                    )
                parts.append("</tbody></table></div></details>")
            parts.append("</div>")
    else:
        parts.append('<p class="empty">Za zvolené obdobie nie sú zaznamenané žiadne PC/Laptop udalosti.</p>')
    parts.append("</section>")

    # Section 4: Garmin telemetry
    parts.append("<section><h2>4. Garmin zdravie a regenerácia</h2>")
    if garmin_rows:
        parts.append(
            '<div class="table-wrap"><table><thead><tr>'
            "<th>Dátum</th><th>Spánok</th><th>Prebudenie</th><th>Body Battery (max/min/akt./+/-)</th>"
            "<th>Stres (priem/max/vysoký)</th><th>HRV / RHR</th><th>Kroky / Aktívne</th><th>Endpointy</th>"
            "</tr></thead><tbody>"
        )
        for gr in garmin_rows:
            d_str = str(gr["calendar_date"])
            ep_cnt = garmin_ep_counts.get(d_str, 0)
            sleep_str = (
                f"{_fmt_hm(gr['sleep_duration_min'])} "
                f"(skóre {gr['sleep_score'] if gr['sleep_score'] is not None else '—'})"
                if gr["sleep_duration_min"] is not None
                else "—"
            )
            latest_bb = latest_bb_by_date.get(d_str)
            akt_bb = f" • akt. {latest_bb[0]} ({latest_bb[1]})" if latest_bb is not None else ""
            bb_str = (
                f"{gr['body_battery_morning_max'] or '—'} / {gr['body_battery_min'] or '—'}"
                f"{akt_bb} (+{gr['body_battery_charged'] or 0}/-{gr['body_battery_drained'] or 0})"
            )
            stress_str = (
                f"{gr['stress_avg'] or '—'} / {gr['stress_max'] or '—'} "
                f"({gr['stress_high_min'] or 0} min)"
            )
            hrv_str = (
                f"{gr['hrv_last_night_avg'] or '—'} ({gr['hrv_status'] or '—'}) / "
                f"{gr['resting_hr'] or '—'} bpm"
            )
            steps_str = f"{gr['steps'] or 0} / {gr['active_minutes'] or 0} min"
            parts.append(
                "<tr>"
                f"<td class='mono'>{_esc(d_str)}</td>"
                f"<td>{_esc(sleep_str)}</td>"
                f"<td class='mono'>{_esc(_fmt_local_dt(gr['sleep_end_at'], tz, with_date=False))}</td>"
                f"<td class='mono'>{_esc(bb_str)}</td>"
                f"<td class='mono'>{_esc(stress_str)}</td>"
                f"<td class='mono'>{_esc(hrv_str)}</td>"
                f"<td class='mono'>{_esc(steps_str)}</td>"
                f"<td class='mono'>{ep_cnt}/9</td>"
                "</tr>"
            )
        parts.append("</tbody></table></div>")
    else:
        parts.append('<p class="empty">Za zvolené obdobie nie sú žiadne Garmin denné metriky.</p>')
    parts.append("</section>")

    # Section 5: Reviews & learned memory
    parts.append("<section><h2>5. Denné reviews a naučená pamäť systému</h2>")
    if review_rows:
        parts.append(
            '<div class="table-wrap"><table><thead><tr>'
            "<th>Dátum</th><th>Stav</th><th>Potvrdené</th><th>Drive export</th><th>AI súhrn a tempo</th>"
            "</tr></thead><tbody>"
        )
        for rv in review_rows:
            badge_cls = f"badge-{rv['status']}"
            summary_bits = [bit for bit in (rv["ai_summary_text"], rv["ai_pace_note"]) if bit]
            parts.append(
                "<tr>"
                f"<td class='mono'>{_esc(rv['local_date'])}</td>"
                f"<td><span class='badge {badge_cls}'>{_esc(rv['status'])}</span></td>"
                f"<td class='mono'>{_esc(_fmt_local_dt(rv['confirmed_at'], tz))}</td>"
                f"<td class='mono'>{_esc(_fmt_local_dt(rv['exported_to_gdrive_at'], tz))}</td>"
                f"<td>{_esc(' | '.join(summary_bits) or '—')}</td>"
                "</tr>"
            )
        parts.append("</tbody></table></div>")
    else:
        parts.append('<p class="empty">Za zvolené obdobie ešte neprebehlo žiadne review.</p>')

    parts.append(
        f"<details><summary>Naučené projekty ({len(project_rows)}), známe miesta ({len(known_place_rows)}) "
        f"a kategórie ({len(category_rows)})</summary>"
    )
    if project_rows:
        parts.append(
            "<h3>Projekty</h3><table><thead><tr><th>Názov</th><th>Klient</th><th>Doména</th><th>Stav</th></tr></thead><tbody>"
        )
        for pr in project_rows:
            parts.append(
                f"<tr><td>{_esc(pr['name'])}</td><td>{_esc(pr['client_name'])}</td>"
                f"<td>{_esc(pr['domain_name'])}</td><td class='mono'>{_esc(pr['status'])}</td></tr>"
            )
        parts.append("</tbody></table>")
    if known_place_rows:
        parts.append(
            "<h3>Známe miesta</h3><table><thead><tr><th>Názov</th><th>Typ</th><th class='num'>Rádius</th><th>Predvolený projekt</th></tr></thead><tbody>"
        )
        for kp in known_place_rows:
            parts.append(
                f"<tr><td>{_esc(kp['name'])}</td><td class='mono'>{_esc(kp['place_type'])}</td>"
                f"<td class='num'>{kp['radius_m']} m</td><td>{_esc(kp['default_project'])}</td></tr>"
            )
        parts.append("</tbody></table>")
    if category_rows:
        parts.append(
            "<h3>Adaptívne kategórie práce</h3><table><thead><tr><th>Kód</th><th>Názov</th><th>Pracovná</th></tr></thead><tbody>"
        )
        for cat in category_rows:
            parts.append(
                f"<tr><td class='mono'>{_esc(cat['code'])}</td><td>{_esc(cat['display_name_sk'])}</td>"
                f"<td>{'áno' if cat['is_work'] else 'nie'}</td></tr>"
            )
        parts.append("</tbody></table>")
    parts.append("</details></section>")

    # Section 6: DB Audit Counts & Sync Timestamps
    parts.append("<section><h2>6. Kontrola integrity databázy (celkové počty v SQLite)</h2>")
    parts.append(
        "<div class='pill-row'>"
        f"<span class='pill'>GPS posledný príjem: <b>{_esc(_fmt_local_dt(last_gps_ts, tz))}</b></span>"
        f"<span class='pill'>PC posledný príjem: <b>{_esc(_fmt_local_dt(last_pc_map.get('pc-home'), tz))}</b></span>"
        f"<span class='pill'>Laptop posledný príjem: <b>{_esc(_fmt_local_dt(last_pc_map.get('laptop-field'), tz))}</b></span>"
        f"<span class='pill'>Garmin sync: <b>{_esc(_fmt_local_dt(last_garmin_ts, tz))}</b></span>"
        f"<span class='pill'>Google Drive export: <b>{_esc(_fmt_local_dt(last_gdrive_ts, tz))}</b></span>"
        "</div>"
    )
    parts.append('<div class="table-wrap"><table><thead><tr><th>Tabuľka</th><th class="num">Počet riadkov celkom</th></tr></thead><tbody>')
    for tbl, cnt in db_counts:
        parts.append(f"<tr><td class='mono'>{_esc(tbl)}</td><td class='num'>{cnt}</td></tr>")
    parts.append("</tbody></table></div></section>")

    parts.extend(["</div>", "</body>", "</html>"])
    html_text = "\n".join(parts)

    stats = {
        "period_label": period_label,
        "start_date": start_iso,
        "end_date": end_iso,
        "work_entries_count": len(work_entries),
        "confirmed_minutes": confirmed_minutes,
        "draft_minutes": draft_minutes,
        "segments_count": len(location_segments),
        "gps_points_count": gps_points_total,
        "pc_active_minutes": pc_summary["total_active_minutes"],
        "garmin_days": len(garmin_rows),
        "reviews_count": len(review_rows),
    }
    return html_text, stats
