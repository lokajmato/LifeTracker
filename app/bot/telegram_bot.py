"""Telegram Long Polling bot with strict user whitelist and Slovak handlers."""

from __future__ import annotations

import logging
import os
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import aiosqlite
import httpx
from telegram import Bot, BotCommand, Update
from telegram.constants import ChatAction
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

from app.ai.agent import LifeTrackerAgent
from app.config import Settings
from app.services.location_processor import process_day_locations
from app.services.pc_summarizer import summarize_day_pc
from app.services.trend_analyzer import compute_workload_and_recovery_trends

logger = logging.getLogger(__name__)

BOT_COMMANDS = [
    BotCommand("today", "Dnešné GPS, PC a Garmin dáta"),
    BotCommand("review", "Spustiť denné zhrnutie"),
    BotCommand("week", "7-dňový prehľad hodín a energie"),
    BotCommand("status", "Stav synchronizácií a RAM"),
]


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
            from datetime import UTC

            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(ZoneInfo(tz_name)).strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return utc_iso


async def format_today_snapshot(
    conn: aiosqlite.Connection,
    settings: Settings,
    target_date: str | None = None,
) -> str:
    """Build a concise Slovak snapshot of today's GPS, PC, Garmin, and work entries."""
    tz_name = settings.app_timezone
    local_date = target_date or datetime.now(ZoneInfo(tz_name)).date().isoformat()

    async with httpx.AsyncClient() as client:
        segments = await process_day_locations(
            conn,
            local_date,
            http_client=client,
            enable_nominatim=True,
        )
    pc = await summarize_day_pc(conn, local_date, tz_name=tz_name)

    async with conn.execute(
        "SELECT * FROM garmin_metrics_daily WHERE calendar_date = ?",
        (local_date,),
    ) as cur:
        garmin = await cur.fetchone()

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
        lines.append("• Zatiaľ žiadne pracovné GPS segmenty.")
    else:
        for seg in visible_segments:
            if seg["segment_type"] == "stay":
                label = seg.get("known_place_name") or seg.get("resolved_address") or "Neznáme miesto"
                lines.append(f"• Pobyt: {label} ({seg['duration_minutes']} min)")
            else:
                km = seg.get("distance_km")
                km_str = f", {km} km" if km is not None else ""
                lines.append(f"• Cesta: {seg['duration_minutes']} min{km_str}")

    lines.append("\n💻 PC aktivita:")
    if not pc["devices"]:
        lines.append("• Zatiaľ žiadne dáta z PC.")
    else:
        for dev_id, info in pc["devices"].items():
            top_apps = ", ".join(
                f"{a['app_name']} ({a['minutes']}m)" for a in info["top_apps"][:3]
            )
            apps_suffix = f" | {top_apps}" if top_apps else ""
            lines.append(
                f"• {dev_id}: {info['active_minutes']} min aktívne "
                f"(po 21:00: {info['late_night_minutes']} min){apps_suffix}"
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
        sleep_h = f"{round(sleep_min / 60.0, 1)} h" if sleep_min is not None else "—"
        lines.append(
            f"• Body Battery: {bb_max or '—'} → {bb_min or '—'} | "
            f"Stres avg: {stress or '—'} | Spánok: {sleep_h} | "
            f"HRV: {hrv or '—'} | Kroky: {steps or '—'}"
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


async def format_system_status(conn: aiosqlite.Connection, settings: Settings) -> str:
    """Return Slovak health summary of device sync timestamps, DB size, and RAM."""
    tz_name = settings.app_timezone

    async with conn.execute("SELECT MAX(received_at) AS ts FROM raw_gps_points") as cur:
        gps_ts = (await cur.fetchone())["ts"]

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

    async with conn.execute("SELECT MAX(exported_to_gdrive_at) AS ts FROM daily_reviews") as cur:
        gdrive_ts = (await cur.fetchone())["ts"]

    db_size_str = "in-memory"
    if settings.database_path != ":memory:":
        db_file = Path(settings.database_path)
        if db_file.exists():
            db_size_str = f"{round(os.path.getsize(db_file) / (1024 * 1024), 2)} MB"

    rss_mb = _get_process_rss_mb()
    ram_str = f"{rss_mb} MB" if rss_mb is not None else "n/a"

    return "\n".join(
        [
            "🩺 Stav systému LifeTracker",
            f"• iPhone GPS (Overland): {_format_ts_local(gps_ts, tz_name)}",
            f"• PC doma (pc-home): {_format_ts_local(pc_map.get('pc-home'), tz_name)}",
            f"• Notebook v teréne (laptop-field): {_format_ts_local(pc_map.get('laptop-field'), tz_name)}",
            f"• Garmin API sync: {_format_ts_local(garmin_ts, tz_name)}",
            f"• Google Drive export: {_format_ts_local(gdrive_ts, tz_name)}",
            f"• SQLite databáza: {db_size_str}",
            f"• RAM procesu: {ram_str}",
        ]
    )


def build_telegram_application(
    settings: Settings,
    conn: aiosqlite.Connection,
    agent: LifeTrackerAgent,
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
            "/status — stav synchronizácií a RAM",
        )

    async def cmd_today(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not is_authorized_update(update, allowed_id):
            return
        text = await format_today_snapshot(conn, settings)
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

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("today", cmd_today))
    app.add_handler(CommandHandler("review", cmd_review))
    app.add_handler(CommandHandler("week", cmd_week))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
    app.add_handler(MessageHandler(filters.VOICE, handle_voice))
    return app
