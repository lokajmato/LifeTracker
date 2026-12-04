"""Telegram Long Polling bot with strict user whitelist and Slovak handlers."""

from __future__ import annotations

import io
import json
import logging
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import aiosqlite
import httpx
from google.auth.exceptions import GoogleAuthError
from googleapiclient.errors import HttpError
from telegram import Bot, BotCommand, Update
from telegram.constants import ChatAction
from telegram.error import TelegramError
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

from app.ai.agent import LifeTrackerAgent
from app.ai.sanitizer import sanitize_text
from app.config import Settings
from app.logging_setup import read_recent_logs, resolve_log_path
from app.services.garmin_sync import GarminSyncClient
from app.services.gdrive_exporter import GoogleDriveExporter
from app.services.inspect_report import build_inspect_html_report, resolve_inspect_range
from app.services.location_processor import (
    match_known_place,
    process_day_locations,
    reverse_geocode_cached,
)
from app.services.pc_summarizer import summarize_day_pc
from app.services.trend_analyzer import compute_workload_and_recovery_trends

logger = logging.getLogger(__name__)

BOT_COMMANDS = [
    BotCommand("today", "Dnešné GPS, PC a Garmin dáta"),
    BotCommand("review", "Spustiť denné zhrnutie"),
    BotCommand("week", "7-dňový prehľad hodín a energie"),
    BotCommand("status", "Stav synchronizácií a RAM"),
    BotCommand("inspect", "HTML výpis dát (today/yesterday/7d/1m)"),
    BotCommand("backup", "Spustiť export a zálohu na Google Drive"),
    BotCommand("logs", "Posledné vývojárske logy"),
]

_DEVICE_LABELS = {
    "pc-home": "PC",
    "laptop-field": "Laptop",
}


def is_authorized_update(update: Update | None, allowed_user_id: int) -> bool:
    """Return True only when update originates from the configured Telegram owner ID."""
    if allowed_user_id <= 0 or update is None:
        return False
    user = getattr(update, "effective_user", None)
    if user is None:
        return False
    return int(user.id) == int(allowed_user_id)


def split_telegram_message(text: str, max_len: int = 4000) -> list[str]:
    """Split long replies into Telegram-safe message chunks."""
    cleaned = (text or "").strip()
    if not cleaned:
        return ["(Prázdna odpoveď)"]
    if len(cleaned) <= max_len:
        return [cleaned]

    chunks: list[str] = []
    remaining = cleaned
    while len(remaining) > max_len:
        split_at = remaining.rfind("\n", 0, max_len)
        if split_at <= 0:
            split_at = remaining.rfind(" ", 0, max_len)
        if split_at <= 0:
            split_at = max_len
        chunks.append(remaining[:split_at].rstrip())
        remaining = remaining[split_at:].lstrip()
    if remaining:
        chunks.append(remaining)
    return chunks


async def send_owner_message(bot: Bot, user_id: int, text: str) -> None:
    """Send a potentially multi-chunk message to the authorized owner chat."""
    for chunk in split_telegram_message(text):
        await bot.send_message(chat_id=user_id, text=chunk)


async def _reply_text_chunks(update: Update, text: str) -> None:
    if update.effective_message is None:
        return
    for chunk in split_telegram_message(text):
        await update.effective_message.reply_text(chunk)


def _get_process_rss_mb() -> float | None:
    """Return current process RSS memory in MB across Linux and Windows."""
    proc_status = Path("/proc/self/status")
    if proc_status.exists():
        for line in proc_status.read_text(encoding="utf-8", errors="ignore").splitlines():
            if line.startswith("VmRSS:"):
                parts = line.split()
                if len(parts) >= 2 and parts[1].isdigit():
                    return round(int(parts[1]) / 1024.0, 1)

    if sys.platform == "win32":
        try:
            import ctypes
            from ctypes import wintypes

            class _ProcessMemoryCounters(ctypes.Structure):
                _fields_ = [
                    ("cb", wintypes.DWORD),
                    ("PageFaultCount", wintypes.DWORD),
                    ("PeakWorkingSetSize", ctypes.c_size_t),
                    ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t),
                    ("PeakPagefileUsage", ctypes.c_size_t),
                ]

            counters = _ProcessMemoryCounters()
            counters.cb = ctypes.sizeof(counters)
            handle = ctypes.windll.kernel32.GetCurrentProcess()
            if ctypes.windll.psapi.GetProcessMemoryInfo(
                handle, ctypes.byref(counters), counters.cb
            ):
                return round(counters.WorkingSetSize / (1024 * 1024), 1)
        except (OSError, AttributeError):
            return None
    return None


def _format_ts_local(utc_iso: str | None, tz_name: str) -> str:
    if not utc_iso:
        return "zatiaľ nič"
    try:
        dt = datetime.fromisoformat(utc_iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(ZoneInfo(tz_name)).strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return utc_iso


def _format_hhmm_local(utc_iso: str | None, tz_name: str) -> str:
    if not utc_iso:
        return "—"
    try:
        dt = datetime.fromisoformat(utc_iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(ZoneInfo(tz_name)).strftime("%H:%M")
    except ValueError:
        return utc_iso


def _format_duration_hm(minutes: float) -> str:
    total_min = max(0, round(minutes))
    hours, mins = divmod(total_min, 60)
    if hours <= 0:
        return f"{mins} min"
    if mins == 0:
        return f"{hours} h"
    return f"{hours} h {mins} min"


async def _extract_latest_body_battery(
    conn: aiosqlite.Connection,
    calendar_date: str,
    tz_name: str,
) -> tuple[int, str] | None:
    """Return latest (level, HH:MM) from raw Garmin body_battery values array."""
    async with conn.execute(
        """
        SELECT payload_json
        FROM garmin_raw_daily
        WHERE calendar_date = ? AND endpoint_type = 'body_battery'
        """,
        (calendar_date,),
    ) as cur:
        row = await cur.fetchone()
    if row is None:
        return None

    try:
        payload = json.loads(row["payload_json"])
    except ValueError:
        return None

    item = payload[0] if isinstance(payload, list) and payload else payload
    if not isinstance(item, dict):
        return None
    values = item.get("bodyBatteryValuesArray")
    if not isinstance(values, list):
        return None

    tz = ZoneInfo(tz_name)
    for entry in reversed(values):
        ts_val: Any = None
        lvl_val: Any = None
        if isinstance(entry, (list, tuple)) and len(entry) >= 2:
            ts_val, lvl_val = entry[0], entry[1]
        elif isinstance(entry, dict):
            ts_val = entry.get("timestamp")
            lvl_val = entry.get("value")
        if lvl_val is None:
            continue
        try:
            level = round(float(lvl_val))
        except (TypeError, ValueError):
            continue
        hh_mm = "—"
        if isinstance(ts_val, (int, float)) and not isinstance(ts_val, bool):
            seconds = ts_val / 1000.0 if ts_val > 1e11 else float(ts_val)
            hh_mm = datetime.fromtimestamp(seconds, tz=UTC).astimezone(tz).strftime("%H:%M")
        return level, hh_mm
    return None


async def format_today_snapshot(
    conn: aiosqlite.Connection,
    settings: Settings,
    target_date: str | None = None,
    garmin_client: GarminSyncClient | None = None,
    enable_nominatim: bool = True,
) -> str:
    """Build a concise Slovak snapshot of today's GPS, PC, Garmin, and work entries."""
    tz_name = settings.app_timezone
    today_local = datetime.now(ZoneInfo(tz_name)).date().isoformat()
    local_date = target_date or today_local

    if garmin_client is not None and local_date == today_local:
        async with conn.execute(
            "SELECT MAX(fetched_at) AS ts FROM garmin_raw_daily WHERE calendar_date = ?",
            (local_date,),
        ) as cur:
            last_fetch_raw = (await cur.fetchone())["ts"]
        should_refresh = True
        if last_fetch_raw:
            try:
                last_dt = datetime.fromisoformat(last_fetch_raw)
                if last_dt.tzinfo is None:
                    last_dt = last_dt.replace(tzinfo=UTC)
                should_refresh = (datetime.now(UTC) - last_dt) >= timedelta(minutes=10)
            except ValueError:
                should_refresh = True
        if should_refresh:
            try:
                await garmin_client.sync_date(conn, local_date)
            except (httpx.HTTPError, ValueError) as exc:
                logger.warning("On-demand /today Garmin sync failed: %s", exc)

    ongoing_until = datetime.now(UTC) if local_date == today_local else None
    async with httpx.AsyncClient() as client:
        segments = await process_day_locations(
            conn,
            local_date,
            http_client=client,
            enable_nominatim=enable_nominatim,
            ongoing_until_utc=ongoing_until,
        )
    pc = await summarize_day_pc(conn, local_date, tz_name=tz_name)

    async with conn.execute(
        "SELECT * FROM garmin_metrics_daily WHERE calendar_date = ?",
        (local_date,),
    ) as cur:
        garmin = await cur.fetchone()
    latest_bb = await _extract_latest_body_battery(conn, local_date, tz_name)

    async with conn.execute(
        """
        SELECT w.duration_minutes, w.status, w.notes, p.name AS project_name, d.display_name_sk
        FROM work_entries w
        JOIN domains d ON d.id = w.domain_id
        LEFT JOIN projects p ON p.id = w.project_id
        WHERE w.local_date = ?
        ORDER BY w.id ASC
        """,
        (local_date,),
    ) as cur:
        entries = await cur.fetchall()

    lines = [f"📅 Prehľad dňa {local_date}"]

    visible_segments = [s for s in segments if not s.get("ignore_for_work")]
    lines.append("\n📍 Poloha a cesty:")
    if not visible_segments:
        async with conn.execute(
            """
            SELECT COUNT(*) AS cnt, MIN(recorded_at) AS min_ts, MAX(recorded_at) AS max_ts
            FROM raw_gps_points
            WHERE local_date = ?
            """,
            (local_date,),
        ) as cur:
            raw_gps = await cur.fetchone()
        gps_cnt = int(raw_gps["cnt"]) if raw_gps is not None else 0
        if gps_cnt > 0:
            start_hh = _format_hhmm_local(raw_gps["min_ts"], tz_name)
            end_hh = _format_hhmm_local(raw_gps["max_ts"], tz_name)
            span_min = 0
            try:
                dt_start = datetime.fromisoformat(raw_gps["min_ts"])
                dt_end = datetime.fromisoformat(raw_gps["max_ts"])
                span_min = max(0, round((dt_end - dt_start).total_seconds() / 60.0))
            except (TypeError, ValueError):
                span_min = 0
            lines.append(
                f"• Zatiaľ {gps_cnt} GPS bodov ({start_hh}–{end_hh}, {span_min} min) — "
                "pobyt sa zapíše od 15 min."
            )
        else:
            lines.append("• Zatiaľ žiadne pracovné GPS segmenty.")
    else:
        for seg in visible_segments:
            t_range = (
                f"{_format_hhmm_local(seg.get('started_at'), tz_name)}–"
                f"{_format_hhmm_local(seg.get('ended_at'), tz_name)}"
            )
            dur_str = _format_duration_hm(float(seg["duration_minutes"]))
            if seg["segment_type"] == "stay":
                label = seg.get("known_place_name") or seg.get("resolved_address") or "Neznáme miesto"
                lines.append(f"• {t_range} Pobyt: {label} ({dur_str})")
            else:
                km = seg.get("distance_km")
                km_str = f", {km} km" if km is not None else ""
                lines.append(f"• {t_range} Cesta: {dur_str}{km_str}")

    lines.append("\n💻 Aktivita na zariadeniach:")
    if not pc["devices"]:
        lines.append("• Zatiaľ žiadne dáta z PC/Laptopu.")
    else:
        for dev_id, info in pc["devices"].items():
            dev_label = _DEVICE_LABELS.get(dev_id, dev_id)
            active_str = _format_duration_hm(float(info["active_minutes"]))
            late_str = _format_duration_hm(float(info["late_night_minutes"]))
            top_apps = ", ".join(
                f"{a['app_name']} ({round(a['minutes'])}m)" for a in info["top_apps"][:3]
            )
            apps_suffix = f" | {top_apps}" if top_apps else ""
            lines.append(
                f"• {dev_label}: {active_str} aktívne (po 21:00: {late_str}){apps_suffix}"
            )

    lines.append("\n⌚ Garmin:")
    if garmin is None:
        lines.append("• Zatiaľ žiadne Garmin metriky.")
    else:
        bb_max = garmin["body_battery_morning_max"]
        bb_min = garmin["body_battery_min"]
        stress = garmin["stress_avg"]
        sleep_min = garmin["sleep_duration_min"]
        hrv = garmin["hrv_last_night_avg"]
        steps = garmin["steps"]
        sleep_h = _format_duration_hm(float(sleep_min)) if sleep_min is not None else "—"
        if latest_bb is not None:
            bb_now_str = f"teraz {latest_bb[0]} ({latest_bb[1]})"
            bb_part = f"Body Battery: ráno {bb_max or '—'} | {bb_now_str} | min {bb_min or '—'}"
        else:
            bb_part = f"Body Battery: {bb_max or '—'} → {bb_min or '—'}"
        lines.append(
            f"• {bb_part} | Stres avg: {stress or '—'} | "
            f"Spánok: {sleep_h} | HRV: {hrv or '—'} | Kroky: {steps or '—'}"
        )

    lines.append("\n📝 Zaznamenaná práca:")
    if not entries:
        lines.append("• Zatiaľ žiadne pracovné záznamy.")
    else:
        for e in entries:
            proj = e["project_name"] or e["display_name_sk"]
            hrs = round(int(e["duration_minutes"]) / 60.0, 2)
            note = f" — {e['notes']}" if e["notes"] else ""
            lines.append(f"• [{e['status']}] {proj}: {hrs} h{note}")

    return "\n".join(lines)


async def format_week_summary(
    conn: aiosqlite.Connection,
    settings: Settings,
    as_of_date: str | None = None,
) -> str:
    """Build a concise Slovak 7-day domain/project & Garmin recovery summary."""
    tz_name = settings.app_timezone
    end_date = as_of_date or datetime.now(ZoneInfo(tz_name)).date().isoformat()
    start_date = (date.fromisoformat(end_date) - timedelta(days=6)).isoformat()

    trends = await compute_workload_and_recovery_trends(
        conn,
        as_of_date=end_date,
        tz_name=tz_name,
        days=7,
    )
    w7 = trends["window_7d"]

    async with conn.execute(
        """
        SELECT COALESCE(p.name, d.display_name_sk) AS label,
               SUM(w.duration_minutes) AS total_min
        FROM work_entries w
        JOIN domains d ON d.id = w.domain_id
        LEFT JOIN projects p ON p.id = w.project_id
        WHERE w.local_date BETWEEN ? AND ?
          AND w.status = 'confirmed'
        GROUP BY COALESCE(p.name, d.display_name_sk)
        ORDER BY total_min DESC
        """,
        (start_date, end_date),
    ) as cur:
        projects = await cur.fetchall()

    lines = [
        f"📊 Týždenný prehľad ({start_date} – {end_date})",
        (
            f"• Celkom potvrdené: {w7['total_work_hours']} h "
            f"(Pracovné: {w7['client_work_hours']} h | Osobné: {w7['personal_projects_hours']} h)"
        ),
        (
            f"• Rozdelenie: Onsite {w7['onsite_hours']} h | Remote {w7['remote_hours']} h | "
            f"Cesty {w7['travel_hours']} h"
        ),
        f"• Nočné PC bloky (>=21:00): {w7['late_night_pc_days']} dní",
    ]
    if projects:
        lines.append("\nProjekty:")
        for row in projects[:8]:
            hrs = round(int(row["total_min"]) / 60.0, 2)
            lines.append(f"• {row['label']}: {hrs} h")

    lines.append(
        "\n⌚ Garmin priemer (7 dní): "
        f"BB ráno {w7['avg_body_battery_morning'] or '—'} | "
        f"Stres {w7['avg_stress'] or '—'} | "
        f"Spánok {w7['avg_sleep_hours'] or '—'} h | "
        f"HRV {w7['avg_hrv'] or '—'}"
    )
    if trends["signals"]:
        lines.append(f"⚠️ Signály: {', '.join(trends['signals'])}")
    return "\n".join(lines)


async def format_system_status(
    conn: aiosqlite.Connection,
    settings: Settings,
    enable_nominatim: bool = True,
) -> str:
    """Return Slovak health summary of device sync timestamps, DB size, and RAM."""
    tz_name = settings.app_timezone
    tz = ZoneInfo(tz_name)

    async with conn.execute(
        "SELECT lat, lon, received_at FROM raw_gps_points ORDER BY recorded_at DESC LIMIT 1"
    ) as cur:
        gps_row = await cur.fetchone()

    gps_ts = gps_row["received_at"] if gps_row is not None else None
    gps_location_str = ""
    if gps_row is not None:
        lat = float(gps_row["lat"])
        lon = float(gps_row["lon"])
        async with conn.execute(
            "SELECT id, name, place_type, lat, lon, radius_m FROM known_places"
        ) as cur:
            known_places = [dict(r) for r in await cur.fetchall()]
        matched = match_known_place(lat, lon, known_places)
        if matched is not None:
            gps_location_str = sanitize_text(matched["name"], max_len=70)
        else:
            resolved_label: str | None = None
            try:
                async with httpx.AsyncClient(timeout=5.0) as client:
                    display_name = await reverse_geocode_cached(
                        conn,
                        lat,
                        lon,
                        http_client=client,
                        enable_nominatim=enable_nominatim,
                    )
                    await conn.commit()
                async with conn.execute(
                    "SELECT road, city FROM geocoding_cache WHERE lat_grid = ? AND lon_grid = ?",
                    (round(lat, 3), round(lon, 3)),
                ) as cur:
                    cache_row = await cur.fetchone()
                if cache_row is not None and (cache_row["road"] or cache_row["city"]):
                    parts = [p for p in (cache_row["road"], cache_row["city"]) if p]
                    resolved_label = ", ".join(parts)
                elif display_name:
                    resolved_label = display_name
            except (httpx.HTTPError, ValueError):
                resolved_label = None
            gps_location_str = sanitize_text(
                resolved_label or f"{lat:.4f}, {lon:.4f}",
                max_len=70,
            )

    gps_line = f"• iPhone GPS: {_format_ts_local(gps_ts, tz_name)}"
    if gps_location_str:
        gps_line = f"{gps_line} ({gps_location_str})"

    async with conn.execute(
        """
        SELECT device_id, MAX(received_at) AS ts
        FROM raw_pc_events
        GROUP BY device_id
        """
    ) as cur:
        pc_map = {r["device_id"]: r["ts"] for r in await cur.fetchall()}

    async with conn.execute("SELECT MAX(fetched_at) AS ts FROM garmin_raw_daily") as cur:
        garmin_ts = (await cur.fetchone())["ts"]

    async with conn.execute(
        """
        SELECT MAX(ts) AS ts FROM (
            SELECT MAX(exported_to_gdrive_at) AS ts FROM daily_reviews
            UNION ALL
            SELECT MAX(exported_to_gdrive_at) AS ts FROM work_entries
        )
        """
    ) as cur:
        gdrive_ts = (await cur.fetchone())["ts"]

    db_line = "• SQLite databáza: in-memory"
    if settings.database_path != ":memory:":
        db_file = Path(settings.database_path)
        db_files = [
            p
            for p in (db_file, Path(f"{db_file}-wal"), Path(f"{db_file}-shm"))
            if p.exists()
        ]
        if db_files:
            total_bytes = sum(p.stat().st_size for p in db_files)
            if total_bytes < 1024 * 1024:
                db_size_str = f"{max(1, round(total_bytes / 1024))} KB"
            else:
                db_size_str = f"{total_bytes / (1024 * 1024):.2f} MB"
            latest_mtime = max(p.stat().st_mtime for p in db_files)
            db_updated_str = datetime.fromtimestamp(latest_mtime, tz=UTC).astimezone(tz).strftime(
                "%Y-%m-%d %H:%M"
            )
            db_line = f"• SQLite databáza: {db_size_str} (aktualizovaná: {db_updated_str})"
        else:
            db_line = "• SQLite databáza: chýba"

    rss_mb = _get_process_rss_mb()
    ram_str = f"{rss_mb} MB" if rss_mb is not None else "n/a"

    return "\n".join(
        [
            "🩺 Stav systému LifeTracker",
            gps_line,
            f"• PC: {_format_ts_local(pc_map.get('pc-home'), tz_name)}",
            f"• Laptop: {_format_ts_local(pc_map.get('laptop-field'), tz_name)}",
            f"• Garmin API sync: {_format_ts_local(garmin_ts, tz_name)}",
            f"• Google Drive export: {_format_ts_local(gdrive_ts, tz_name)}",
            db_line,
            f"• RAM procesu: {ram_str}",
        ]
    )


def build_telegram_application(
    settings: Settings,
    conn: aiosqlite.Connection,
    agent: LifeTrackerAgent,
    garmin_client: GarminSyncClient | None = None,
    gdrive_exporter: GoogleDriveExporter | None = None,
) -> Application[Any, Any, Any, Any, Any, Any]:
    """Build PTB v21+ Application without internal updater (managed by FastAPI lifespan)."""
    app = Application.builder().token(settings.telegram_bot_token.strip()).updater(None).build()
    allowed_id = settings.allowed_telegram_user_id

    async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not is_authorized_update(update, allowed_id):
            return
        await _reply_text_chunks(
            update,
            "Ahoj! Som LifeTracker 🤖\n"
            "Môžeš mi poslať ľubovoľnú textovú správu alebo hlasovku po slovensky, "
            "prípadne použiť príkazy:\n"
            "/today — dnešné GPS, PC a Garmin dáta\n"
            "/review — spustiť denné zhrnutie (voliteľne /review YYYY-MM-DD)\n"
            "/week — 7-dňový prehľad hodín a energie\n"
            "/status — stav synchronizácií a RAM\n"
            "/inspect — HTML výpis uložených dát (today, yesterday, 7d, 1m)\n"
            "/backup — export a záloha na Google Drive\n"
            "/logs — posledné vývojárske logy",
        )

    async def cmd_today(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not is_authorized_update(update, allowed_id):
            return
        if update.effective_chat is not None:
            await context.bot.send_chat_action(
                chat_id=update.effective_chat.id, action=ChatAction.TYPING
            )
        text = await format_today_snapshot(conn, settings, garmin_client=garmin_client)
        await _reply_text_chunks(update, text)

    async def cmd_review(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not is_authorized_update(update, allowed_id):
            return
        if update.effective_chat is not None:
            await context.bot.send_chat_action(
                chat_id=update.effective_chat.id, action=ChatAction.TYPING
            )
        target_date = datetime.now(ZoneInfo(settings.app_timezone)).date().isoformat()
        if context.args:
            candidate = context.args[0].strip()
            try:
                date.fromisoformat(candidate)
                target_date = candidate
            except ValueError:
                await _reply_text_chunks(
                    update, "Neplatný formát dátumu. Použi napríklad `/review 2026-12-03`."
                )
                return

        reply = await agent.generate_daily_review(target_date)
        await _reply_text_chunks(update, reply)

    async def cmd_backup(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not is_authorized_update(update, allowed_id):
            return
        if update.effective_chat is not None:
            await context.bot.send_chat_action(
                chat_id=update.effective_chat.id, action=ChatAction.TYPING
            )
        target_date: str | None = None
        if context.args:
            candidate = context.args[0].strip()
            try:
                date.fromisoformat(candidate)
                target_date = candidate
            except ValueError:
                await _reply_text_chunks(
                    update, "Neplatný formát dátumu. Použi napríklad `/backup 2026-12-04`."
                )
                return

        exporter = gdrive_exporter or GoogleDriveExporter(settings)
        try:
            result = await exporter.run_nightly_export(conn, target_date=target_date)
        except (OSError, ValueError, RuntimeError, GoogleAuthError, HttpError) as exc:
            logger.exception("Manual /backup failed")
            await _reply_text_chunks(update, f"⚠️ Záloha na Google Drive zlyhala: {exc}")
            return

        if result.get("status") == "skipped":
            await _reply_text_chunks(
                update,
                "ℹ️ Google Drive export zatiaľ nie je nakonfigurovaný "
                f"(chýba OAuth token na `{settings.gdrive_token_path}`).",
            )
            return

        dates_str = ", ".join(result.get("exported_dates", [])) or "žiadne"
        backup_str = result.get("backup_filename") or "žiadna (in-memory DB)"
        await _reply_text_chunks(
            update,
            "☁️ Google Drive export a záloha dokončené:\n"
            f"• Riadky do Google Sheets: {result.get('exported_rows', 0)}\n"
            f"• Denné snapshoty (MD/JSON): {dates_str}\n"
            f"• SQLite záloha: {backup_str}\n"
            f"• Premazané staré zálohy (>30 dní): {result.get('pruned_backups', 0)}",
        )

    async def cmd_week(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not is_authorized_update(update, allowed_id):
            return
        text = await format_week_summary(conn, settings)
        await _reply_text_chunks(update, text)

    async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not is_authorized_update(update, allowed_id):
            return
        text = await format_system_status(conn, settings)
        await _reply_text_chunks(update, text)

    async def cmd_logs(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not is_authorized_update(update, allowed_id):
            return
        line_count = 30
        if context.args:
            try:
                line_count = int(context.args[0])
            except ValueError:
                await _reply_text_chunks(update, "Zadaj počet riadkov, napr. `/logs 40`.")
                return
        text = read_recent_logs(resolve_log_path(settings.database_path), lines=line_count)
        await _reply_text_chunks(update, text)

    async def cmd_inspect(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not is_authorized_update(update, allowed_id):
            return
        if update.effective_message is None:
            return
        if update.effective_chat is not None:
            await context.bot.send_chat_action(
                chat_id=update.effective_chat.id, action=ChatAction.UPLOAD_DOCUMENT
            )
        period_arg = context.args[0] if context.args else None
        try:
            start_date, end_date, label, filename = resolve_inspect_range(
                period_arg, tz_name=settings.app_timezone
            )
        except ValueError:
            await _reply_text_chunks(
                update,
                "Neplatné obdobie. Použi `/inspect` (`today`), `/inspect yesterday`, "
                "`/inspect 7d`, `/inspect 1m` alebo `/inspect YYYY-MM-DD`.",
            )
            return

        html_text, stats = await build_inspect_html_report(
            conn,
            start_date,
            end_date,
            label,
            tz_name=settings.app_timezone,
        )
        range_lbl = (
            stats["start_date"]
            if stats["start_date"] == stats["end_date"]
            else f"{stats['start_date']} → {stats['end_date']}"
        )
        caption = (
            f"🔎 LifeTracker Inspect ({label}: {range_lbl})\n"
            f"• Záznamy práce: {stats['work_entries_count']} | "
            f"GPS segmenty: {stats['segments_count']} ({stats['gps_points_count']} bodov)\n"
            f"• PC aktívne: {_format_duration_hm(stats['pc_active_minutes'])} | "
            f"Garmin dní: {stats['garmin_days']}"
        )
        doc = io.BytesIO(html_text.encode("utf-8"))
        doc.name = filename
        await update.effective_message.reply_document(
            document=doc,
            filename=filename,
            caption=caption,
        )

    async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not is_authorized_update(update, allowed_id):
            return
        if update.effective_message is None or not update.effective_message.text:
            return
        stripped = update.effective_message.text.strip()
        if stripped.startswith("/"):
            parts = stripped.split()
            cmd = parts[0].lstrip("/").split("@", 1)[0].lower()
            if cmd == "start":
                await cmd_start(update, context)
                return
            if cmd == "today":
                await cmd_today(update, context)
                return
            if cmd == "week":
                await cmd_week(update, context)
                return
            if cmd == "status":
                await cmd_status(update, context)
                return
            if cmd == "logs":
                context.args = parts[1:]
                await cmd_logs(update, context)
                return
            if cmd == "inspect":
                context.args = parts[1:]
                await cmd_inspect(update, context)
                return
            if cmd == "backup":
                context.args = parts[1:]
                await cmd_backup(update, context)
                return
            if cmd == "review":
                context.args = parts[1:]
                await cmd_review(update, context)
                return
        if update.effective_chat is not None:
            await context.bot.send_chat_action(
                chat_id=update.effective_chat.id, action=ChatAction.TYPING
            )
        reply = await agent.handle_user_message(user_text=update.effective_message.text)
        await _reply_text_chunks(update, reply)

    async def handle_voice(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not is_authorized_update(update, allowed_id):
            return
        if update.effective_message is None or update.effective_message.voice is None:
            return
        if update.effective_chat is not None:
            await context.bot.send_chat_action(
                chat_id=update.effective_chat.id, action=ChatAction.TYPING
            )
        voice = update.effective_message.voice
        tg_file = await voice.get_file()
        audio_bytes = bytes(await tg_file.download_as_bytearray())
        mime_type = voice.mime_type or "audio/ogg"
        reply = await agent.handle_user_message(
            audio_bytes=audio_bytes,
            audio_mime_type=mime_type,
        )
        await _reply_text_chunks(update, reply)

    async def handle_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
        logger.exception("Unhandled Telegram bot error", exc_info=context.error)
        if isinstance(update, Update) and is_authorized_update(update, allowed_id):
            try:
                await _reply_text_chunks(
                    update,
                    "⚠️ Nastala neočakávaná chyba. Podrobnosti sú v vývojárskom logu (/logs).",
                )
            except TelegramError:
                logger.warning("Failed to send error notice to Telegram owner")

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("today", cmd_today))
    app.add_handler(CommandHandler("review", cmd_review))
    app.add_handler(CommandHandler("week", cmd_week))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("inspect", cmd_inspect))
    app.add_handler(CommandHandler("backup", cmd_backup))
    app.add_handler(CommandHandler("logs", cmd_logs))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
    app.add_handler(MessageHandler(filters.VOICE, handle_voice))
    app.add_error_handler(handle_error)
    return app
