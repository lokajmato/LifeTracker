"""Unit tests for Phase 4 Google Drive exporter, atomic SQLite backup, and OAuth setup."""

from __future__ import annotations

import gzip
import re
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from app.bot.telegram_bot import format_system_status
from app.config import Settings
from app.db.connection import init_db
from app.scheduler.jobs import run_nightly_gdrive_export_job
from app.services.gdrive_exporter import (
    SHEET_HEADERS,
    GoogleDriveExporter,
    build_daily_snapshot_markdown_and_json,
    create_atomic_sqlite_backup,
)
from scripts import gdrive_auth_setup


class _FakeRequest:
    def __init__(self, payload: Any) -> None:
        self._payload = payload

    def execute(self) -> Any:
        return self._payload


class _FakeDriveFilesResource:
    def __init__(self, initial_files: list[dict[str, Any]] | None = None) -> None:
        self._seq = 100
        self.files: dict[str, dict[str, Any]] = {}
        self.contents: dict[str, bytes] = {}
        self.deleted_ids: list[str] = []
        for item in initial_files or []:
            self.files[item["id"]] = dict(item)

    def _next_id(self) -> str:
        self._seq += 1
        return f"file-{self._seq}"

    @staticmethod
    def _extract_media_bytes(media_body: Any) -> bytes:
        if media_body is None:
            return b""
        if hasattr(media_body, "_fd"):
            media_body._fd.seek(0)
            return bytes(media_body._fd.read())
        if hasattr(media_body, "_filename"):
            return Path(media_body._filename).read_bytes()
        return b""

    def list(self, q: str = "", spaces: str = "drive", fields: str = "", pageSize: int = 100) -> Any:
        _ = (spaces, fields, pageSize)
        name_match = re.search(r"name = '([^']+)'", q)
        parent_match = re.search(r"'([^']+)' in parents", q)
        mime_match = re.search(r"mimeType = '([^']+)'", q)
        require_not_trashed = "trashed = false" in q

        results = []
        for item in self.files.values():
            if require_not_trashed and item.get("trashed", False):
                continue
            if name_match and item["name"] != name_match.group(1):
                continue
            if parent_match and parent_match.group(1) not in item.get("parents", []):
                continue
            if mime_match and item.get("mimeType") != mime_match.group(1):
                continue
            results.append({"id": item["id"], "name": item["name"]})
        return _FakeRequest({"files": results})

    def create(self, body: dict[str, Any], media_body: Any = None, fields: str = "id") -> Any:
        _ = fields
        file_id = self._next_id()
        record = {
            "id": file_id,
            "name": body["name"],
            "mimeType": body.get("mimeType", "application/octet-stream"),
            "parents": list(body.get("parents", [])),
            "trashed": False,
        }
        self.files[file_id] = record
        if media_body is not None:
            self.contents[file_id] = self._extract_media_bytes(media_body)
        return _FakeRequest({"id": file_id})

    def update(self, fileId: str, media_body: Any = None, fields: str = "id") -> Any:
        _ = fields
        if media_body is not None:
            self.contents[fileId] = self._extract_media_bytes(media_body)
        return _FakeRequest({"id": fileId})

    def delete(self, fileId: str) -> Any:
        self.deleted_ids.append(fileId)
        self.files.pop(fileId, None)
        self.contents.pop(fileId, None)
        return _FakeRequest({})


class _FakeDriveService:
    def __init__(self, initial_files: list[dict[str, Any]] | None = None) -> None:
        self._files = _FakeDriveFilesResource(initial_files=initial_files)

    def files(self) -> _FakeDriveFilesResource:
        return self._files


class _FakeSheetsValuesResource:
    def __init__(self) -> None:
        self.rows_by_sheet: dict[str, list[list[Any]]] = {}

    def get(self, spreadsheetId: str, range: str) -> Any:
        _ = range
        rows = self.rows_by_sheet.get(spreadsheetId, [])
        return _FakeRequest({"values": rows[:1] if rows else []})

    def update(
        self,
        spreadsheetId: str,
        range: str,
        valueInputOption: str,
        body: dict[str, Any],
    ) -> Any:
        _ = (range, valueInputOption)
        values = list(body.get("values", []))
        existing = self.rows_by_sheet.setdefault(spreadsheetId, [])
        if not existing:
            existing.extend(values)
        else:
            existing[0] = values[0]
        return _FakeRequest({"updatedRows": len(values)})

    def append(
        self,
        spreadsheetId: str,
        range: str,
        valueInputOption: str,
        insertDataOption: str,
        body: dict[str, Any],
    ) -> Any:
        _ = (range, valueInputOption, insertDataOption)
        values = list(body.get("values", []))
        self.rows_by_sheet.setdefault(spreadsheetId, []).extend(values)
        return _FakeRequest({"updates": {"updatedRows": len(values)}})


class _FakeSheetsSpreadsheetsResource:
    def __init__(self) -> None:
        self._values = _FakeSheetsValuesResource()

    def values(self) -> _FakeSheetsValuesResource:
        return self._values


class _FakeSheetsService:
    def __init__(self) -> None:
        self._spreadsheets = _FakeSheetsSpreadsheetsResource()

    def spreadsheets(self) -> _FakeSheetsSpreadsheetsResource:
        return self._spreadsheets


async def _seed_sample_day(db: Any, local_date: str = "2026-12-03") -> None:
    now_iso = "2026-12-03T19:30:00+00:00"
    async with db.execute("SELECT id FROM domains WHERE code = 'client_work'") as cur:
        domain_row = await cur.fetchone()
    domain_id = int(domain_row["id"])

    await db.execute(
        """
        INSERT INTO projects (domain_id, name, client_name, status, created_at, updated_at)
        VALUES (?, 'Dolny Kubin - PEC', 'Zakaznik X', 'active', ?, ?)
        """,
        (domain_id, now_iso, now_iso),
    )
    async with db.execute("SELECT last_insert_rowid() AS id") as cur:
        project_id = int((await cur.fetchone())["id"])

    await db.execute(
        """
        INSERT INTO work_categories (code, display_name_sk, is_work, sort_order, created_at)
        VALUES ('commissioning', 'Uvadzanie do prevadzky', 1, 10, ?)
        """,
        (now_iso,),
    )
    async with db.execute("SELECT last_insert_rowid() AS id") as cur:
        cat_id = int((await cur.fetchone())["id"])

    # Confirmed entry (should export) + draft entry (must NOT export)
    await db.execute(
        """
        INSERT INTO work_entries (
            local_date, domain_id, project_id, category_id, location_type, device_source,
            duration_minutes, estimation_method, status, notes, created_at, updated_at
        ) VALUES
        (?, ?, ?, ?, 'onsite', 'combined', 450, 'exact_sensor', 'confirmed', 'Zapajanie pece', ?, ?),
        (?, ?, ?, ?, 'remote', 'laptop-field', 60, 'fuzzy_split', 'draft', 'Rozpracovany draft', ?, ?)
        """,
        (
            local_date, domain_id, project_id, cat_id, now_iso, now_iso,
            local_date, domain_id, project_id, cat_id, now_iso, now_iso,
        ),
    )

    # Known places: client_site vs personal (personal must be excluded from snapshot!)
    await db.execute(
        """
        INSERT INTO known_places (name, place_type, lat, lon, radius_m, created_at, updated_at)
        VALUES
        ('Fabrika Dolny Kubin', 'client_site', 49.209, 19.303, 200, ?, ?),
        ('Plavaren Relax', 'personal', 49.100, 19.200, 150, ?, ?)
        """,
        (now_iso, now_iso, now_iso, now_iso),
    )
    async with db.execute("SELECT id, place_type FROM known_places") as cur:
        place_map = {r["place_type"]: int(r["id"]) for r in await cur.fetchall()}

    await db.execute(
        """
        INSERT INTO location_segments (
            local_date, segment_type, started_at, ended_at, duration_minutes,
            center_lat, center_lon, known_place_id, created_at
        ) VALUES
        (?, 'stay', '2026-12-03T07:30:00+00:00', '2026-12-03T15:00:00+00:00', 450, 49.209, 19.303, ?, ?),
        (?, 'stay', '2026-12-03T17:00:00+00:00', '2026-12-03T18:30:00+00:00', 90, 49.100, 19.200, ?, ?)
        """,
        (local_date, place_map["client_site"], now_iso, local_date, place_map["personal"], now_iso),
    )

    await db.execute(
        """
        INSERT INTO garmin_metrics_daily (
            calendar_date, sleep_duration_min, sleep_score, body_battery_morning_max,
            body_battery_min, stress_avg, hrv_last_night_avg, hrv_status, resting_hr, steps, updated_at
        ) VALUES (?, 430, 81, 88, 29, 34, 52.0, 'BALANCED', 54, 8200, ?)
        """,
        (local_date, now_iso),
    )
    await db.execute(
        """
        INSERT INTO daily_reviews (local_date, status, ai_summary_text, ai_pace_note, confirmed_at, updated_at)
        VALUES (?, 'confirmed', 'Silny den na prevadzke.', 'Dobra regeneracia.', ?, ?)
        """,
        (local_date, now_iso, now_iso),
    )
    await db.commit()


async def test_atomic_sqlite_backup_creates_restorable_gzip(tmp_path: Path) -> None:
    db_path = tmp_path / "live.db"
    db = await init_db(str(db_path))
    try:
        await _seed_sample_day(db, "2026-12-03")
        gz_path = tmp_path / "backups" / "lifetracker_2026-12-04.db.gz"
        result_path = create_atomic_sqlite_backup(str(db_path), gz_path)
        assert result_path.is_file()
        assert result_path.stat().st_size > 0

        restored_path = tmp_path / "restored.db"
        with gzip.open(result_path, "rb") as gz_in:
            restored_path.write_bytes(gz_in.read())

        check_conn = sqlite3.connect(str(restored_path))
        try:
            integrity = check_conn.execute("PRAGMA integrity_check").fetchone()[0]
            assert integrity == "ok"
            confirmed_count = check_conn.execute(
                "SELECT COUNT(*) FROM work_entries WHERE status = 'confirmed'"
            ).fetchone()[0]
            assert confirmed_count == 1
        finally:
            check_conn.close()
    finally:
        await db.close()


async def test_snapshot_excludes_personal_places_and_draft_entries(tmp_path: Path) -> None:
    db_path = tmp_path / "snap.db"
    db = await init_db(str(db_path))
    try:
        await _seed_sample_day(db, "2026-12-03")
        md_text, payload = await build_daily_snapshot_markdown_and_json(db, "2026-12-03")

        assert len(payload["work_entries"]) == 1
        assert payload["work_entries"][0]["hours"] == 7.5
        assert payload["total_work_hours"] == 7.5
        assert "Zapajanie pece" in md_text
        assert "Rozpracovany draft" not in md_text

        place_labels = [seg["place_label"] for seg in payload["location_segments"]]
        assert "Fabrika Dolny Kubin" in place_labels
        assert "Plavaren Relax" not in place_labels
        assert "Plavaren Relax" not in md_text
    finally:
        await db.close()


async def test_gdrive_exporter_idempotent_export_and_30day_pruning(tmp_path: Path) -> None:
    db_path = tmp_path / "export.db"
    db = await init_db(str(db_path))
    try:
        await _seed_sample_day(db, "2026-12-03")
        settings = Settings(
            database_path=str(db_path),
            gdrive_token_path=str(tmp_path / "missing_token.json"),
            gdrive_spreadsheet_name="LifeTracker_Log",
        )

        # Unconfigured skips cleanly
        unconfigured = GoogleDriveExporter(settings)
        assert unconfigured.is_configured() is False
        skipped = await run_nightly_gdrive_export_job(db, settings, unconfigured)
        assert skipped["status"] == "skipped"

        # Pre-seed Backups folder with 1 stale (>30 days) + 1 recent backup
        fake_drive = _FakeDriveService(
            initial_files=[
                {
                    "id": "folder-root",
                    "name": "LifeTracker",
                    "mimeType": "application/vnd.google-apps.folder",
                    "parents": [],
                },
                {
                    "id": "folder-backups",
                    "name": "Backups",
                    "mimeType": "application/vnd.google-apps.folder",
                    "parents": ["folder-root"],
                },
                {
                    "id": "old-backup-1",
                    "name": "lifetracker_2026-10-01.db.gz",
                    "mimeType": "application/gzip",
                    "parents": ["folder-backups"],
                },
                {
                    "id": "recent-backup-1",
                    "name": "lifetracker_2026-11-20.db.gz",
                    "mimeType": "application/gzip",
                    "parents": ["folder-backups"],
                },
            ]
        )
        fake_sheets = _FakeSheetsService()
        exporter = GoogleDriveExporter(settings, drive_service=fake_drive, sheets_service=fake_sheets)

        run_time = datetime(2026, 12, 4, 1, 30, tzinfo=UTC)  # 02:30 Europe/Bratislava
        result1 = await exporter.run_nightly_export(db, now_utc=run_time)

        assert result1["status"] == "ok"
        assert result1["exported_rows"] == 1
        assert result1["exported_dates"] == ["2026-12-03"]
        assert result1["backup_uploaded"] is True
        assert result1["backup_filename"] == "lifetracker_2026-12-04.db.gz"
        assert result1["pruned_backups"] == 1
        assert "old-backup-1" in fake_drive._files.deleted_ids
        assert "recent-backup-1" in fake_drive._files.files

        # Verify Google Sheet headers + 1 row appended
        sheet_id = result1["spreadsheet_id"]
        sheet_rows = fake_sheets._spreadsheets._values.rows_by_sheet[sheet_id]
        assert sheet_rows[0] == SHEET_HEADERS
        assert sheet_rows[1][0] == "2026-12-03"
        assert sheet_rows[1][2] == "Dolny Kubin - PEC"
        assert sheet_rows[1][6] == 7.5

        # Verify uploaded MD + JSON + HTML + compressed DB backup
        uploaded_names = {item["name"]: item["id"] for item in fake_drive._files.files.values()}
        assert "2026-12-03.md" in uploaded_names
        assert "2026-12-03.json" in uploaded_names
        assert "2026-12-03.html" in uploaded_names
        assert "lifetracker_2026-12-04.db.gz" in uploaded_names

        gz_bytes = fake_drive._files.contents[uploaded_names["lifetracker_2026-12-04.db.gz"]]
        decompressed = gzip.decompress(gz_bytes)
        assert decompressed.startswith(b"SQLite format 3\x00")

        # Verify daily_reviews marked as exported
        async with db.execute(
            "SELECT status, exported_to_gdrive_at FROM daily_reviews WHERE local_date = '2026-12-03'"
        ) as cur:
            rev = await cur.fetchone()
        assert rev["status"] == "exported"
        assert rev["exported_to_gdrive_at"] is not None

        # Second run must NOT duplicate already exported work_entries rows
        result2 = await exporter.run_nightly_export(db, now_utc=run_time)
        assert result2["exported_rows"] == 0
        assert len(fake_sheets._spreadsheets._values.rows_by_sheet[sheet_id]) == 2
    finally:
        await db.close()


def test_gdrive_auth_setup_cli_and_missing_secret(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    missing_exit = gdrive_auth_setup.main(
        [
            "--client-secret",
            str(tmp_path / "does_not_exist.json"),
            "--output",
            str(tmp_path / "token.json"),
        ]
    )
    assert missing_exit == 1

    secret_file = tmp_path / "client_secret.json"
    secret_file.write_text('{"installed": {"client_id": "test"}}', encoding="utf-8")
    out_token = tmp_path / "secrets" / "gdrive_token.json"

    class _FakeCreds:
        def to_json(self) -> str:
            return '{"token": "fake-access", "refresh_token": "fake-refresh"}'

    class _FakeFlow:
        def run_local_server(self, port: int = 0, access_type: str = "", prompt: str = "") -> Any:
            assert port == 0
            assert access_type == "offline"
            assert prompt == "consent"
            return _FakeCreds()

    monkeypatch.setattr(
        gdrive_auth_setup.InstalledAppFlow,
        "from_client_secrets_file",
        lambda path, scopes: _FakeFlow(),
    )
    ok_exit = gdrive_auth_setup.main(
        ["--client-secret", str(secret_file), "--output", str(out_token)]
    )
    assert ok_exit == 0
    assert out_token.is_file()
    assert "fake-refresh" in out_token.read_text(encoding="utf-8")


async def test_export_without_daily_review_records_status_timestamp(tmp_path: Path) -> None:
    db_path = tmp_path / "empty_review.db"
    db = await init_db(str(db_path))
    try:
        settings = Settings(
            database_path=str(db_path),
            gdrive_token_path=str(tmp_path / "unused.json"),
            gdrive_spreadsheet_name="LifeTracker_Log",
        )
        exporter = GoogleDriveExporter(
            settings,
            drive_service=_FakeDriveService(),
            sheets_service=_FakeSheetsService(),
        )
        run_time = datetime(2026, 12, 4, 15, 0, tzinfo=UTC)
        res = await exporter.run_nightly_export(db, now_utc=run_time)
        assert res["status"] == "ok"

        async with db.execute(
            "SELECT status, exported_to_gdrive_at FROM daily_reviews WHERE local_date = '2026-12-03'"
        ) as cur:
            row = await cur.fetchone()
        assert row is not None
        assert row["status"] == "pending"
        assert row["exported_to_gdrive_at"] is not None

        status_text = await format_system_status(db, settings, enable_nominatim=False)
        assert "Google Drive export: zatiaľ nič" not in status_text
        assert "Google Drive export: 2026-12-04 16:00" in status_text
    finally:
        await db.close()


async def test_gdrive_exporter_retries_on_broken_pipe_without_duplicate_sheet_rows(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Transient BrokenPipeError retries with fresh clients and never duplicates Sheet rows."""
    from app.services import gdrive_exporter as ge_mod

    db_path = tmp_path / "retry.db"
    token_path = tmp_path / "gdrive_token.json"
    token_path.write_text('{"token": "ok"}', encoding="utf-8")
    db = await init_db(str(db_path))
    try:
        async with db.execute("SELECT id FROM domains WHERE code = 'client_work'") as cur:
            domain_id = (await cur.fetchone())["id"]
        await db.execute(
            """
            INSERT INTO work_entries (
                local_date, domain_id, location_type, device_source,
                duration_minutes, estimation_method, status, notes, created_at, updated_at
            ) VALUES (
                '2026-12-07', ?, 'remote', 'pc-home', 60, 'exact_sensor',
                'confirmed', 'Test retry', '2026-12-07T20:00:00Z', '2026-12-07T20:00:00Z'
            )
            """,
            (domain_id,),
        )
        await db.commit()

        shared_drive_files = _FakeDriveFilesResource()
        shared_sheets_values = _FakeSheetsValuesResource()
        attempts = 0
        closed_services: list[str] = []

        class _ClosableDrive:
            def __init__(self, fail_once: bool) -> None:
                self._fail_once = fail_once
                self._failed = False

            def files(self) -> Any:
                outer = self

                class _Proxy:
                    def __getattr__(self, name: str) -> Any:
                        if outer._fail_once and not outer._failed and name == "list":
                            outer._failed = True
                            raise BrokenPipeError(32, "Broken pipe")
                        return getattr(shared_drive_files, name)

                return _Proxy()

            def close(self) -> None:
                closed_services.append("drive")

        class _ClosableSheets:
            def spreadsheets(self) -> Any:
                class _Spreadsheets:
                    def values(self) -> _FakeSheetsValuesResource:
                        return shared_sheets_values

                return _Spreadsheets()

            def close(self) -> None:
                closed_services.append("sheets")

        class _FakeCreds:
            expired = False
            refresh_token = "r"
            valid = True

        monkeypatch.setattr(
            ge_mod.Credentials,
            "from_authorized_user_file",
            lambda *a, **kw: _FakeCreds(),
        )
        monkeypatch.setattr(ge_mod.time, "sleep", lambda _s: None)

        def fake_build(service_name: str, _version: str, **_kwargs: Any) -> Any:
            nonlocal attempts
            if service_name == "drive":
                attempts += 1
                return _ClosableDrive(fail_once=(attempts == 1))
            return _ClosableSheets()

        monkeypatch.setattr(ge_mod, "build", fake_build)

        settings = Settings(
            database_path=str(db_path),
            gdrive_token_path=str(token_path),
            gdrive_spreadsheet_name="LifeTracker_Log",
        )
        exporter = GoogleDriveExporter(settings)

        run_time = datetime(2026, 12, 8, 1, 30, tzinfo=UTC)
        res = await exporter.run_nightly_export(db, now_utc=run_time)
        assert res["status"] == "ok"
        assert res["exported_rows"] == 1
        assert attempts == 2
        assert closed_services == ["drive", "sheets", "drive", "sheets"]

        # Sheet has 1 header row + 1 data row (no duplicates)
        assert len(shared_sheets_values.rows_by_sheet) == 1
        rows = next(iter(shared_sheets_values.rows_by_sheet.values()))
        assert len(rows) == 2

        # A second run builds brand-new clients again (never reuses stale cached ones)
        res2 = await exporter.run_nightly_export(db, now_utc=run_time)
        assert res2["status"] == "ok"
        assert res2["exported_rows"] == 0
        assert attempts == 3
    finally:
        await db.close()
