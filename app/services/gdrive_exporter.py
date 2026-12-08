"""Google Drive & Google Sheets exporter plus atomic SQLite backup service."""

from __future__ import annotations

import asyncio
import gzip
import io
import json
import logging
import re
import sqlite3
import tempfile
import time
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import aiosqlite
from google.auth.exceptions import GoogleAuthError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaFileUpload, MediaIoBaseUpload

from app.config import Settings
from app.services.inspect_report import build_inspect_html_report
from app.services.pc_summarizer import summarize_day_pc

logger = logging.getLogger(__name__)

GDRIVE_SCOPES = [
    "https://www.googleapis.com/auth/drive.file",
    "https://www.googleapis.com/auth/spreadsheets",
]
SHEET_HEADERS = [
    "Date",
    "Domain",
    "Project",
    "Category",
    "Location Type",
    "Device",
    "Hours",
    "Method",
    "Notes",
]
BACKUP_RETENTION_DAYS = 30
FOLDER_MIME_TYPE = "application/vnd.google-apps.folder"
SPREADSHEET_MIME_TYPE = "application/vnd.google-apps.spreadsheet"
_BACKUP_NAME_RE = re.compile(r"^lifetracker_(\d{4}-\d{2}-\d{2})\.db\.gz$")


def _escape_drive_q(value: str) -> str:
    return value.replace("\\", "\\\\").replace("'", "\\'")


def create_atomic_sqlite_backup(db_path: str, output_gz_path: Path) -> Path:
    """Create a consistent WAL-safe SQLite backup compressed with gzip."""
    source_path = Path(db_path)
    if db_path == ":memory:" or not source_path.is_file():
        raise FileNotFoundError(f"SQLite database file not found for backup: {db_path}")

    output_gz_path.parent.mkdir(parents=True, exist_ok=True)
    temp_sqlite_path = output_gz_path.parent / f".{output_gz_path.stem}.sqlite.tmp"

    src_conn: sqlite3.Connection | None = None
    dst_conn: sqlite3.Connection | None = None
    try:
        src_conn = sqlite3.connect(str(source_path), timeout=30.0)
        dst_conn = sqlite3.connect(str(temp_sqlite_path))
        src_conn.backup(dst_conn)
    finally:
        if dst_conn is not None:
            dst_conn.close()
        if src_conn is not None:
            src_conn.close()

    try:
        with temp_sqlite_path.open("rb") as raw_in, gzip.open(output_gz_path, "wb") as gz_out:
            while chunk := raw_in.read(65536):
                gz_out.write(chunk)
    finally:
        temp_sqlite_path.unlink(missing_ok=True)

    return output_gz_path


async def build_daily_snapshot_markdown_and_json(
    conn: aiosqlite.Connection,
    local_date: str,
    tz_name: str = "Europe/Bratislava",
) -> tuple[str, dict[str, Any]]:
    """Build daily Markdown and structured JSON snapshots (excluding personal places)."""
    async with conn.execute(
        """
        SELECT
            we.id,
            we.local_date,
            d.code AS domain_code,
            d.display_name_sk AS domain_name_sk,
            COALESCE(p.name, 'Nepriradený projekt') AS project_name,
            COALESCE(wc.display_name_sk, wc.code, 'Nekategorizované') AS category_name,
            we.location_type,
            we.device_source,
            we.duration_minutes,
            we.estimation_method,
            COALESCE(we.notes, '') AS notes
        FROM work_entries we
        JOIN domains d ON d.id = we.domain_id
        LEFT JOIN projects p ON p.id = we.project_id
        LEFT JOIN work_categories wc ON wc.id = we.category_id
        WHERE we.local_date = ? AND we.status = 'confirmed'
        ORDER BY we.id ASC
        """,
        (local_date,),
    ) as cur:
        work_rows = [dict(row) for row in await cur.fetchall()]

    work_entries = [
        {
            **row,
            "hours": round(row["duration_minutes"] / 60.0, 2),
        }
        for row in work_rows
    ]
    total_work_hours = round(sum(row["duration_minutes"] for row in work_rows) / 60.0, 2)

    async with conn.execute(
        """
        SELECT
            ls.id,
            ls.segment_type,
            ls.started_at,
            ls.ended_at,
            ls.duration_minutes,
            ls.distance_km,
            COALESCE(kp.name, ls.resolved_address, 'Neznáma lokalita') AS place_label,
            COALESCE(kp.place_type, 'unclassified') AS place_type
        FROM location_segments ls
        LEFT JOIN known_places kp ON kp.id = ls.known_place_id
        WHERE ls.local_date = ?
          AND COALESCE(kp.place_type, 'unclassified') != 'personal'
        ORDER BY ls.started_at ASC
        """,
        (local_date,),
    ) as cur:
        location_segments = [dict(row) for row in await cur.fetchall()]

    async with conn.execute(
        """
        SELECT status, ai_summary_text, ai_pace_note, confirmed_at
        FROM daily_reviews
        WHERE local_date = ?
        """,
        (local_date,),
    ) as cur:
        review_row = await cur.fetchone()
    daily_review = dict(review_row) if review_row is not None else None

    async with conn.execute(
        """
        SELECT
            sleep_duration_min,
            sleep_score,
            body_battery_morning_max,
            body_battery_min,
            stress_avg,
            hrv_last_night_avg,
            hrv_status,
            resting_hr,
            steps,
            active_minutes
        FROM garmin_metrics_daily
        WHERE calendar_date = ?
        """,
        (local_date,),
    ) as cur:
        garmin_row = await cur.fetchone()
    garmin_summary = dict(garmin_row) if garmin_row is not None else None

    pc_summary = await summarize_day_pc(conn, local_date, tz_name=tz_name)

    payload: dict[str, Any] = {
        "local_date": local_date,
        "timezone": tz_name,
        "generated_at": datetime.now(UTC).isoformat(),
        "total_work_hours": total_work_hours,
        "work_entries": work_entries,
        "location_segments": location_segments,
        "pc_summary": pc_summary,
        "garmin_summary": garmin_summary,
        "daily_review": daily_review,
    }

    lines = [
        f"# LifeTracker — {local_date}",
        "",
        f"**Celkový odpracovaný čas:** {total_work_hours:.2f} h",
        "",
        "## Potvrdené pracovné záznamy",
    ]
    if work_entries:
        lines.extend(
            [
                "| Doména | Projekt | Kategória | Lokalita | Zariadenie | Hodiny | Metóda | Poznámka |",
                "| --- | --- | --- | --- | --- | ---: | --- | --- |",
            ]
        )
        for entry in work_entries:
            note_clean = str(entry["notes"]).replace("|", "/").replace("\n", " ").strip()
            lines.append(
                f"| {entry['domain_name_sk']} | {entry['project_name']} | "
                f"{entry['category_name']} | {entry['location_type']} | "
                f"{entry['device_source']} | {entry['hours']:.2f} | "
                f"{entry['estimation_method']} | {note_clean} |"
            )
    else:
        lines.append("_Žiadne potvrdené pracovné záznamy._")

    lines.extend(["", "## Lokácie a presuny (bez osobných miest)"])
    if location_segments:
        for seg in location_segments:
            dist = f", {seg['distance_km']:.1f} km" if seg["distance_km"] is not None else ""
            lines.append(
                f"- **{seg['segment_type']}**: {seg['place_label']} "
                f"({seg['duration_minutes']} min{dist})"
            )
    else:
        lines.append("_Žiadne pracovné/neutrálne segmenty polohy._")

    lines.extend(
        [
            "",
            "## PC aktivita",
            f"- Aktívny čas spolu: {pc_summary['total_active_minutes']} min",
            f"- Neskorá nočná aktivita: {pc_summary['total_late_night_minutes']} min",
        ]
    )

    lines.extend(["", "## Garmin zdravie a regenerácia"])
    if garmin_summary is not None:
        lines.append(
            f"- Spánok: {garmin_summary.get('sleep_duration_min') or 'n/a'} min "
            f"(skóre {garmin_summary.get('sleep_score') or 'n/a'})"
        )
        lines.append(
            f"- Body Battery: max {garmin_summary.get('body_battery_morning_max') or 'n/a'} / "
            f"min {garmin_summary.get('body_battery_min') or 'n/a'}"
        )
        lines.append(
            f"- Stres priemer: {garmin_summary.get('stress_avg') or 'n/a'}, "
            f"HRV: {garmin_summary.get('hrv_last_night_avg') or 'n/a'} "
            f"({garmin_summary.get('hrv_status') or 'n/a'}), "
            f"RHR: {garmin_summary.get('resting_hr') or 'n/a'}, "
            f"Kroky: {garmin_summary.get('steps') or 'n/a'}"
        )
    else:
        lines.append("_Garmin súhrn pre tento deň nie je k dispozícii._")

    if daily_review is not None and (
        daily_review.get("ai_summary_text") or daily_review.get("ai_pace_note")
    ):
        lines.extend(["", "## Denný súhrn AI"])
        if daily_review.get("ai_summary_text"):
            lines.append(str(daily_review["ai_summary_text"]))
        if daily_review.get("ai_pace_note"):
            lines.append(f"\n_Tempo a regenerácia:_ {daily_review['ai_pace_note']}")

    return "\n".join(lines) + "\n", payload


class GoogleDriveExporter:
    """Exports confirmed work entries to Google Sheets plus daily snapshots and .db.gz backups."""

    def __init__(
        self,
        settings: Settings,
        drive_service: Any | None = None,
        sheets_service: Any | None = None,
    ) -> None:
        self.settings = settings
        self._injected_drive = drive_service
        self._injected_sheets = sheets_service

    def is_configured(self) -> bool:
        """Return True if injected services or an OAuth token JSON file exist."""
        if self._injected_drive is not None and self._injected_sheets is not None:
            return True
        return Path(self.settings.gdrive_token_path).is_file()

    def _open_services_sync(self) -> tuple[Any, Any, bool]:
        if self._injected_drive is not None and self._injected_sheets is not None:
            return self._injected_drive, self._injected_sheets, False

        token_path = Path(self.settings.gdrive_token_path)
        if not token_path.is_file():
            raise FileNotFoundError(
                f"Google Drive OAuth token not found at {token_path}. "
                "Run scripts/gdrive_auth_setup.py first."
            )

        creds = Credentials.from_authorized_user_file(str(token_path), scopes=GDRIVE_SCOPES)
        if creds.expired and creds.refresh_token:
            creds.refresh(Request())
            try:
                token_path.write_text(creds.to_json(), encoding="utf-8")
            except OSError as exc:
                logger.warning("Could not persist refreshed Google OAuth token: %s", exc)

        if not creds.valid:
            raise RuntimeError(
                "Google Drive OAuth token is invalid and could not be refreshed."
            )

        drive = build("drive", "v3", credentials=creds, cache_discovery=False)
        sheets = build("sheets", "v4", credentials=creds, cache_discovery=False)
        return drive, sheets, True

    @staticmethod
    def _close_services_sync(drive: Any, sheets: Any) -> None:
        for service in (drive, sheets):
            close_fn = getattr(service, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except OSError:
                    pass

    def _find_file_sync(
        self,
        drive: Any,
        name: str,
        parent_id: str | None = None,
        mime_type: str | None = None,
    ) -> str | None:
        clauses = [
            f"name = '{_escape_drive_q(name)}'",
            "trashed = false",
        ]
        if parent_id is not None:
            clauses.append(f"'{_escape_drive_q(parent_id)}' in parents")
        if mime_type is not None:
            clauses.append(f"mimeType = '{_escape_drive_q(mime_type)}'")

        resp = (
            drive.files()
            .list(
                q=" and ".join(clauses),
                spaces="drive",
                fields="files(id, name)",
                pageSize=5,
            )
            .execute()
        )
        files = resp.get("files", [])
        return str(files[0]["id"]) if files else None

    def _get_or_create_folder_sync(
        self,
        drive: Any,
        name: str,
        parent_id: str | None = None,
    ) -> str:
        existing_id = self._find_file_sync(
            drive,
            name=name,
            parent_id=parent_id,
            mime_type=FOLDER_MIME_TYPE,
        )
        if existing_id is not None:
            return existing_id

        body: dict[str, Any] = {
            "name": name,
            "mimeType": FOLDER_MIME_TYPE,
        }
        if parent_id is not None:
            body["parents"] = [parent_id]

        created = drive.files().create(body=body, fields="id").execute()
        return str(created["id"])

    def _upsert_text_file_sync(
        self,
        drive: Any,
        name: str,
        parent_id: str,
        content: str,
        mime_type: str,
    ) -> str:
        media = MediaIoBaseUpload(
            io.BytesIO(content.encode("utf-8")),
            mimetype=mime_type,
            resumable=False,
        )
        existing_id = self._find_file_sync(drive, name=name, parent_id=parent_id)
        if existing_id is not None:
            updated = drive.files().update(fileId=existing_id, media_body=media, fields="id").execute()
            return str(updated["id"])

        created = (
            drive.files()
            .create(
                body={"name": name, "parents": [parent_id]},
                media_body=media,
                fields="id",
            )
            .execute()
        )
        return str(created["id"])

    def _upsert_binary_file_sync(
        self,
        drive: Any,
        name: str,
        parent_id: str,
        file_path: Path,
        mime_type: str,
    ) -> str:
        media = MediaFileUpload(str(file_path), mimetype=mime_type, resumable=True)
        existing_id = self._find_file_sync(drive, name=name, parent_id=parent_id)
        if existing_id is not None:
            updated = drive.files().update(fileId=existing_id, media_body=media, fields="id").execute()
            return str(updated["id"])

        created = (
            drive.files()
            .create(
                body={"name": name, "parents": [parent_id]},
                media_body=media,
                fields="id",
            )
            .execute()
        )
        return str(created["id"])

    def _get_or_create_spreadsheet_sync(
        self,
        drive: Any,
        sheets: Any,
        title: str,
        parent_id: str,
    ) -> str:
        spreadsheet_id = self._find_file_sync(
            drive,
            name=title,
            parent_id=parent_id,
            mime_type=SPREADSHEET_MIME_TYPE,
        )
        if spreadsheet_id is None:
            created = (
                drive.files()
                .create(
                    body={
                        "name": title,
                        "mimeType": SPREADSHEET_MIME_TYPE,
                        "parents": [parent_id],
                    },
                    fields="id",
                )
                .execute()
            )
            spreadsheet_id = str(created["id"])

        header_resp = (
            sheets.spreadsheets()
            .values()
            .get(spreadsheetId=spreadsheet_id, range="A1:I1")
            .execute()
        )
        if not header_resp.get("values"):
            (
                sheets.spreadsheets()
                .values()
                .update(
                    spreadsheetId=spreadsheet_id,
                    range="A1:I1",
                    valueInputOption="RAW",
                    body={"values": [SHEET_HEADERS]},
                )
                .execute()
            )
        return spreadsheet_id

    def _append_sheet_rows_sync(
        self,
        sheets: Any,
        spreadsheet_id: str,
        rows: list[list[Any]],
    ) -> int:
        if not rows:
            return 0
        (
            sheets.spreadsheets()
            .values()
            .append(
                spreadsheetId=spreadsheet_id,
                range="A:I",
                valueInputOption="USER_ENTERED",
                insertDataOption="INSERT_ROWS",
                body={"values": rows},
            )
            .execute()
        )
        return len(rows)

    def _prune_old_backups_sync(
        self,
        drive: Any,
        backups_folder_id: str,
        cutoff_date: date,
    ) -> int:
        resp = (
            drive.files()
            .list(
                q=f"'{_escape_drive_q(backups_folder_id)}' in parents and trashed = false",
                spaces="drive",
                fields="files(id, name)",
                pageSize=200,
            )
            .execute()
        )
        pruned = 0
        for item in resp.get("files", []):
            match = _BACKUP_NAME_RE.match(str(item.get("name", "")))
            if not match:
                continue
            file_date = date.fromisoformat(match.group(1))
            if file_date < cutoff_date:
                drive.files().delete(fileId=item["id"]).execute()
                pruned += 1
        return pruned

    def _export_batch_sync(
        self,
        sheet_rows: list[list[Any]],
        snapshots: list[tuple[str, str, str, str]],
        backup_date_str: str,
        db_path: str,
    ) -> dict[str, Any]:
        remaining_sheet_rows = list(sheet_rows)
        total_exported_rows = 0
        max_attempts = 3

        for attempt in range(1, max_attempts + 1):
            drive = None
            sheets = None
            owns_services = False
            try:
                drive, sheets, owns_services = self._open_services_sync()

                root_folder_id = self._get_or_create_folder_sync(drive, "LifeTracker")
                daily_folder_id = self._get_or_create_folder_sync(
                    drive, "Daily", parent_id=root_folder_id
                )
                backups_folder_id = self._get_or_create_folder_sync(
                    drive, "Backups", parent_id=root_folder_id
                )

                spreadsheet_id = self._get_or_create_spreadsheet_sync(
                    drive,
                    sheets,
                    title=self.settings.gdrive_spreadsheet_name,
                    parent_id=root_folder_id,
                )
                if remaining_sheet_rows:
                    exported_now = self._append_sheet_rows_sync(
                        sheets, spreadsheet_id, remaining_sheet_rows
                    )
                    total_exported_rows += exported_now
                    remaining_sheet_rows = []

                month_folders: dict[str, str] = {}
                for snap_date, md_content, json_content, html_content in snapshots:
                    month_key = snap_date[:7]
                    if month_key not in month_folders:
                        month_folders[month_key] = self._get_or_create_folder_sync(
                            drive, month_key, parent_id=daily_folder_id
                        )
                    month_folder_id = month_folders[month_key]
                    self._upsert_text_file_sync(
                        drive,
                        name=f"{snap_date}.md",
                        parent_id=month_folder_id,
                        content=md_content,
                        mime_type="text/markdown",
                    )
                    self._upsert_text_file_sync(
                        drive,
                        name=f"{snap_date}.json",
                        parent_id=month_folder_id,
                        content=json_content,
                        mime_type="application/json",
                    )
                    self._upsert_text_file_sync(
                        drive,
                        name=f"{snap_date}.html",
                        parent_id=month_folder_id,
                        content=html_content,
                        mime_type="text/html",
                    )

                backup_uploaded = False
                backup_filename: str | None = None
                if db_path != ":memory:" and Path(db_path).is_file():
                    backup_filename = f"lifetracker_{backup_date_str}.db.gz"
                    with tempfile.TemporaryDirectory() as tmp_dir:
                        gz_path = Path(tmp_dir) / backup_filename
                        create_atomic_sqlite_backup(db_path, gz_path)
                        self._upsert_binary_file_sync(
                            drive,
                            name=backup_filename,
                            parent_id=backups_folder_id,
                            file_path=gz_path,
                            mime_type="application/gzip",
                        )
                    backup_uploaded = True

                cutoff_date = date.fromisoformat(backup_date_str) - timedelta(
                    days=BACKUP_RETENTION_DAYS
                )
                pruned_backups = self._prune_old_backups_sync(
                    drive, backups_folder_id, cutoff_date
                )

                return {
                    "spreadsheet_id": spreadsheet_id,
                    "exported_rows": total_exported_rows,
                    "backup_uploaded": backup_uploaded,
                    "backup_filename": backup_filename,
                    "pruned_backups": pruned_backups,
                }
            except (
                BrokenPipeError,
                ConnectionResetError,
                ConnectionAbortedError,
                TimeoutError,
            ) as exc:
                if attempt >= max_attempts:
                    raise
                logger.warning(
                    "Transient Google Drive socket error on attempt %d/%d (%s); retrying with fresh client",
                    attempt,
                    max_attempts,
                    exc,
                )
                time.sleep(1.0 * attempt)
            finally:
                if owns_services:
                    self._close_services_sync(drive, sheets)

        raise RuntimeError("Unreachable retry loop exit in _export_batch_sync")

    async def run_nightly_export(
        self,
        conn: aiosqlite.Connection,
        target_date: str | None = None,
        now_utc: datetime | None = None,
    ) -> dict[str, Any]:
        """Export confirmed work entries, daily snapshots, and atomic SQLite backup to Drive."""
        if not self.is_configured():
            logger.info("Google Drive export skipped (OAuth token not configured)")
            return {
                "status": "skipped",
                "reason": "not_configured",
                "exported_rows": 0,
                "exported_dates": [],
                "backup_uploaded": False,
                "backup_filename": None,
                "pruned_backups": 0,
            }

        current_utc = now_utc or datetime.now(UTC)
        tz = ZoneInfo(self.settings.app_timezone)
        today_local = current_utc.astimezone(tz).date()
        yesterday_local = (today_local - timedelta(days=1)).isoformat()

        entry_query = """
            SELECT
                we.id,
                we.local_date,
                d.display_name_sk AS domain_name_sk,
                COALESCE(p.name, 'Nepriradený projekt') AS project_name,
                COALESCE(wc.display_name_sk, wc.code, 'Nekategorizované') AS category_name,
                we.location_type,
                we.device_source,
                we.duration_minutes,
                we.estimation_method,
                COALESCE(we.notes, '') AS notes
            FROM work_entries we
            JOIN domains d ON d.id = we.domain_id
            LEFT JOIN projects p ON p.id = we.project_id
            LEFT JOIN work_categories wc ON wc.id = we.category_id
            WHERE we.status = 'confirmed' AND we.exported_to_gdrive_at IS NULL
        """
        params: tuple[Any, ...] = ()
        if target_date is not None:
            entry_query += " AND we.local_date = ?"
            params = (target_date,)
        entry_query += " ORDER BY we.local_date ASC, we.id ASC"

        async with conn.execute(entry_query, params) as cur:
            pending_entries = [dict(row) for row in await cur.fetchall()]

        entry_ids = [int(row["id"]) for row in pending_entries]
        sheet_rows = [
            [
                row["local_date"],
                row["domain_name_sk"],
                row["project_name"],
                row["category_name"],
                row["location_type"],
                row["device_source"],
                round(row["duration_minutes"] / 60.0, 2),
                row["estimation_method"],
                row["notes"],
            ]
            for row in pending_entries
        ]

        if target_date is not None:
            snapshot_dates = [target_date]
        else:
            date_set = {str(row["local_date"]) for row in pending_entries}
            async with conn.execute(
                """
                SELECT local_date
                FROM daily_reviews
                WHERE exported_to_gdrive_at IS NULL
                  AND status IN ('confirmed', 'draft_proposed')
                """
            ) as cur:
                for row in await cur.fetchall():
                    date_set.add(str(row["local_date"]))
            date_set.add(yesterday_local)
            snapshot_dates = sorted(date_set)

        snapshots: list[tuple[str, str, str, str]] = []
        for snap_date in snapshot_dates:
            md_text, payload_dict = await build_daily_snapshot_markdown_and_json(
                conn, snap_date, tz_name=self.settings.app_timezone
            )
            snap_day = date.fromisoformat(snap_date)
            html_text, _ = await build_inspect_html_report(
                conn,
                snap_day,
                snap_day,
                snap_date,
                tz_name=self.settings.app_timezone,
                enable_nominatim=False,
            )
            snapshots.append(
                (
                    snap_date,
                    md_text,
                    json.dumps(payload_dict, ensure_ascii=False, indent=2),
                    html_text,
                )
            )

        backup_date_str = target_date or today_local.isoformat()
        try:
            remote_result = await asyncio.to_thread(
                self._export_batch_sync,
                sheet_rows,
                snapshots,
                backup_date_str,
                self.settings.database_path,
            )
        except (OSError, ValueError, RuntimeError, GoogleAuthError, HttpError) as exc:
            logger.error("Google Drive export failed: %s", exc)
            raise

        now_iso = current_utc.isoformat()
        if entry_ids:
            placeholders = ",".join("?" for _ in entry_ids)
            await conn.execute(
                f"UPDATE work_entries SET exported_to_gdrive_at = ?, updated_at = ? "
                f"WHERE id IN ({placeholders})",
                [now_iso, now_iso, *entry_ids],
            )

        for snap_date in snapshot_dates:
            await conn.execute(
                """
                INSERT INTO daily_reviews (local_date, status, exported_to_gdrive_at, updated_at)
                VALUES (?, 'pending', ?, ?)
                ON CONFLICT(local_date) DO UPDATE SET
                    exported_to_gdrive_at = excluded.exported_to_gdrive_at,
                    status = CASE
                        WHEN daily_reviews.status = 'confirmed' THEN 'exported'
                        ELSE daily_reviews.status
                    END,
                    updated_at = excluded.updated_at
                """,
                (snap_date, now_iso, now_iso),
            )

        await conn.commit()
        logger.info(
            "Google Drive export finished (rows=%s, snapshots=%s, backup=%s, pruned=%s)",
            remote_result["exported_rows"],
            snapshot_dates,
            remote_result["backup_filename"],
            remote_result["pruned_backups"],
        )
        return {
            "status": "ok",
            "exported_rows": remote_result["exported_rows"],
            "exported_dates": snapshot_dates,
            "spreadsheet_id": remote_result["spreadsheet_id"],
            "backup_uploaded": remote_result["backup_uploaded"],
            "backup_filename": remote_result["backup_filename"],
            "pruned_backups": remote_result["pruned_backups"],
        }
