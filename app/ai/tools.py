"""Strictly typed, parameterized Pydantic AI tools (no raw SQL, shell, or HTTP)."""

from __future__ import annotations

import json
import re
from collections import defaultdict
from datetime import UTC, date, datetime
from typing import Any, Literal
from zoneinfo import ZoneInfo

import aiosqlite
from google.genai import types
from pydantic import BaseModel, Field, ValidationError, field_validator, model_validator

from app.ai.sanitizer import sanitize_text, sanitize_value
from app.services.pc_summarizer import summarize_day_pc
from app.services.trend_analyzer import compute_workload_and_recovery_trends

MAX_ANALYTICS_RANGE_DAYS = 365
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_CODE_RE = re.compile(r"^[a-z0-9_]{2,50}$")


def _parse_iso_date(value: str, field_name: str = "date") -> str:
    if not _DATE_RE.match(value):
        raise ValueError(f"{field_name} must be in YYYY-MM-DD format")
    date.fromisoformat(value)
    return value


def _validate_date_span(date_from: str, date_to: str) -> tuple[str, str]:
    d_from = date.fromisoformat(_parse_iso_date(date_from, "date_from"))
    d_to = date.fromisoformat(_parse_iso_date(date_to, "date_to"))
    if d_from > d_to:
        raise ValueError("date_from must be less than or equal to date_to")
    if (d_to - d_from).days + 1 > MAX_ANALYTICS_RANGE_DAYS:
        raise ValueError(f"Date range cannot exceed {MAX_ANALYTICS_RANGE_DAYS} days")
    return date_from, date_to


def _now_utc_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _to_local_hhmm(utc_iso: str | None, tz_name: str) -> str | None:
    """Format a UTC ISO-8601 timestamp in local HH:MM (e.g., Europe/Bratislava)."""
    if not utc_iso:
        return None
    try:
        dt = datetime.fromisoformat(utc_iso)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(ZoneInfo(tz_name)).strftime("%H:%M")


# ---------------------------------------------------------------------------
# Pydantic Input Models
# ---------------------------------------------------------------------------


class GetProjectSummaryInput(BaseModel):
    project_name: str = Field(min_length=1, max_length=120)
    date_from: str
    date_to: str

    @model_validator(mode="after")
    def validate_dates(self) -> GetProjectSummaryInput:
        _validate_date_span(self.date_from, self.date_to)
        return self


class GetCategoryBreakdownInput(BaseModel):
    date_from: str
    date_to: str
    domain_code: str | None = Field(default=None, max_length=60)
    project_name: str | None = Field(default=None, max_length=120)

    @model_validator(mode="after")
    def validate_dates(self) -> GetCategoryBreakdownInput:
        _validate_date_span(self.date_from, self.date_to)
        return self


class GetWorkloadTrendInput(BaseModel):
    days: int = Field(default=14, ge=1, le=90)


class GetDayDetailsInput(BaseModel):
    local_date: str

    @field_validator("local_date")
    @classmethod
    def check_date(cls, v: str) -> str:
        return _parse_iso_date(v, "local_date")


class SaveKnownPlaceInput(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    place_type: Literal["client_site", "home", "office", "personal", "other"]
    lat: float = Field(ge=-90.0, le=90.0)
    lon: float = Field(ge=-180.0, le=180.0)
    default_project_name: str | None = Field(default=None, max_length=120)
    radius_m: int = Field(default=200, ge=20, le=5000)


class CreateProjectInput(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    domain_code: str = Field(min_length=1, max_length=60)
    client_name: str | None = Field(default=None, max_length=120)
    keywords: list[str] = Field(default_factory=list, max_length=25)
    notes: str | None = Field(default=None, max_length=600)


class WorkEntryDraft(BaseModel):
    domain_code: str = Field(min_length=1, max_length=60)
    duration_minutes: int = Field(ge=1, le=1440)
    project_name: str | None = Field(default=None, max_length=120)
    category_code: str | None = Field(default=None, max_length=60)
    location_type: Literal["onsite", "remote", "travel", "other"] = "remote"
    device_source: Literal["gps", "pc-home", "laptop-field", "combined", "manual"] = "combined"
    estimation_method: Literal["exact_sensor", "fuzzy_split", "manual"] = "fuzzy_split"
    started_at: str | None = Field(default=None, max_length=40)
    ended_at: str | None = Field(default=None, max_length=40)
    distance_km: float | None = Field(default=None, ge=0.0, le=5000.0)
    notes: str = Field(default="", max_length=500)


class ProposeWorkEntriesInput(BaseModel):
    local_date: str
    entries: list[WorkEntryDraft] = Field(min_length=1, max_length=30)

    @field_validator("local_date")
    @classmethod
    def check_date(cls, v: str) -> str:
        return _parse_iso_date(v, "local_date")


class ConfirmDailyReviewInput(BaseModel):
    local_date: str
    ai_pace_note: str | None = Field(default=None, max_length=600)

    @field_validator("local_date")
    @classmethod
    def check_date(cls, v: str) -> str:
        return _parse_iso_date(v, "local_date")


class NewCategoryDef(BaseModel):
    code: str = Field(min_length=2, max_length=50)
    display_name_sk: str = Field(min_length=1, max_length=80)
    description: str | None = Field(default=None, max_length=300)
    is_work: bool = True

    @field_validator("code")
    @classmethod
    def check_code(cls, v: str) -> str:
        cleaned = v.strip().lower()
        if not _CODE_RE.match(cleaned):
            raise ValueError("category code must match ^[a-z0-9_]{2,50}$")
        return cleaned


class CategoryAssignment(BaseModel):
    work_entry_id: int = Field(ge=1)
    category_code: str = Field(min_length=2, max_length=50)

    @field_validator("category_code")
    @classmethod
    def check_code(cls, v: str) -> str:
        cleaned = v.strip().lower()
        if not _CODE_RE.match(cleaned):
            raise ValueError("category_code must match ^[a-z0-9_]{2,50}$")
        return cleaned


class ApplyWeeklyCategorizationInput(BaseModel):
    assignments: list[CategoryAssignment] = Field(min_length=1, max_length=200)
    new_categories: list[NewCategoryDef] = Field(default_factory=list, max_length=30)


# ---------------------------------------------------------------------------
# Gemini FunctionDeclaration Schemas (clean flat JSON Schema without $defs)
# ---------------------------------------------------------------------------


def get_gemini_tool_declarations() -> list[types.FunctionDeclaration]:
    """Return Gemini FunctionDeclarations for all 9 allowlisted LifeTracker tools."""
    return [
        types.FunctionDeclaration(
            name="get_project_summary",
            description=(
                "Vráti sumár hodín pre projekt v danom dátumovom rozsahu (max 365 dní) "
                "rozdelený podľa kategórií (alebo Nezaradené) a typu lokality."
            ),
            parameters_json_schema={
                "type": "object",
                "properties": {
                    "project_name": {"type": "string", "description": "Názov projektu"},
                    "date_from": {"type": "string", "description": "Začiatok YYYY-MM-DD"},
                    "date_to": {"type": "string", "description": "Koniec YYYY-MM-DD"},
                },
                "required": ["project_name", "date_from", "date_to"],
            },
        ),
        types.FunctionDeclaration(
            name="get_category_breakdown",
            description=(
                "Vráti potvrdené hodiny zoskupené podľa domény a kategórie práce "
                "v rozsahu dátumov, voliteľne filtrované podľa domény alebo projektu."
            ),
            parameters_json_schema={
                "type": "object",
                "properties": {
                    "date_from": {"type": "string", "description": "Začiatok YYYY-MM-DD"},
                    "date_to": {"type": "string", "description": "Koniec YYYY-MM-DD"},
                    "domain_code": {
                        "type": "string",
                        "description": "Voliteľný kód domény (client_work | personal_projects)",
                    },
                    "project_name": {"type": "string", "description": "Voliteľný názov projektu"},
                },
                "required": ["date_from", "date_to"],
            },
        ),
        types.FunctionDeclaration(
            name="get_workload_and_garmin_trend",
            description=(
                "Vráti denné pracovné hodiny, cestovanie, nočnú prácu na PC a Garmin "
                "metriky regenerácie (Body Battery, stres, spánok, HRV) za posledných N dní."
            ),
            parameters_json_schema={
                "type": "object",
                "properties": {
                    "days": {
                        "type": "integer",
                        "description": "Počet dní dozadu (1 až 90, predvolene 14)",
                    }
                },
                "required": ["days"],
            },
        ),
        types.FunctionDeclaration(
            name="get_day_details",
            description=(
                "Vráti detail dňa: GPS segmenty (bez osobných miest), sumár PC aktivity "
                "po zariadeniach, pracovné záznamy, Garmin metriky a stav denného review."
            ),
            parameters_json_schema={
                "type": "object",
                "properties": {
                    "local_date": {"type": "string", "description": "Dátum YYYY-MM-DD"},
                },
                "required": ["local_date"],
            },
        ),
        types.FunctionDeclaration(
            name="save_known_place",
            description=(
                "Uloží novo rozpoznané GPS miesto (vrátane place_type='personal' pre "
                "voľnočasové miesta, ktoré sa potom v práci ignorujú)."
            ),
            parameters_json_schema={
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Názov miesta"},
                    "place_type": {
                        "type": "string",
                        "enum": ["client_site", "home", "office", "personal", "other"],
                    },
                    "lat": {"type": "number", "description": "Zemepisná šírka"},
                    "lon": {"type": "number", "description": "Zemepisná dĺžka"},
                    "default_project_name": {
                        "type": "string",
                        "description": "Voliteľný predvolený názov projektu",
                    },
                    "radius_m": {
                        "type": "integer",
                        "description": "Polomer v metroch (predvolene 200)",
                    },
                },
                "required": ["name", "place_type", "lat", "lon"],
            },
        ),
        types.FunctionDeclaration(
            name="create_project",
            description=(
                "Vytvorí nový projekt pod aktívnou doménou (client_work alebo personal_projects)."
            ),
            parameters_json_schema={
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Názov projektu"},
                    "domain_code": {
                        "type": "string",
                        "description": "Kód domény (client_work | personal_projects)",
                    },
                    "client_name": {"type": "string", "description": "Voliteľný názov klienta"},
                    "keywords": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Voliteľné kľúčové slová z názvov okien",
                    },
                    "notes": {
                        "type": "string",
                        "description": "Voliteľný podrobnejší popis projektu pre rozpoznávanie kontextu",
                    },
                },
                "required": ["name", "domain_code"],
            },
        ),
        types.FunctionDeclaration(
            name="propose_work_entries",
            description=(
                "Nahradí draftové pracovné záznamy pre daný deň novým návrhom (status='draft') "
                "a vráti prehľad na potvrdenie používateľom. Nikdy nemaže confirmed záznamy."
            ),
            parameters_json_schema={
                "type": "object",
                "properties": {
                    "local_date": {"type": "string", "description": "Dátum YYYY-MM-DD"},
                    "entries": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "domain_code": {"type": "string"},
                                "duration_minutes": {"type": "integer"},
                                "project_name": {"type": "string"},
                                "category_code": {"type": "string"},
                                "location_type": {
                                    "type": "string",
                                    "enum": ["onsite", "remote", "travel", "other"],
                                },
                                "device_source": {
                                    "type": "string",
                                    "enum": ["gps", "pc-home", "laptop-field", "combined", "manual"],
                                },
                                "estimation_method": {
                                    "type": "string",
                                    "enum": ["exact_sensor", "fuzzy_split", "manual"],
                                },
                                "started_at": {"type": "string"},
                                "ended_at": {"type": "string"},
                                "distance_km": {
                                    "type": "number",
                                    "description": "Najazdené kilometre pre cestu/presun",
                                },
                                "notes": {"type": "string"},
                            },
                            "required": ["domain_code", "duration_minutes"],
                        },
                    },
                },
                "required": ["local_date", "entries"],
            },
        ),
        types.FunctionDeclaration(
            name="confirm_daily_review",
            description=(
                "Potvrdí draftové pracovné záznamy pre daný deň (draft -> confirmed) a uzavrie "
                "denné review. Volať až po súhlase používateľa."
            ),
            parameters_json_schema={
                "type": "object",
                "properties": {
                    "local_date": {"type": "string", "description": "Dátum YYYY-MM-DD"},
                    "ai_pace_note": {
                        "type": "string",
                        "description": "Voliteľná stručná poznámka k tempu/regenerácii",
                    },
                },
                "required": ["local_date"],
            },
        ),
        types.FunctionDeclaration(
            name="apply_weekly_categorization",
            description=(
                "Vytvorí schválené kategórie práce a priradí ich existujúcim pracovným záznamom. "
                "Volať až po schválení nedeľného návrhu používateľom."
            ),
            parameters_json_schema={
                "type": "object",
                "properties": {
                    "new_categories": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "code": {"type": "string"},
                                "display_name_sk": {"type": "string"},
                                "description": {"type": "string"},
                                "is_work": {"type": "boolean"},
                            },
                            "required": ["code", "display_name_sk"],
                        },
                    },
                    "assignments": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "work_entry_id": {"type": "integer"},
                                "category_code": {"type": "string"},
                            },
                            "required": ["work_entry_id", "category_code"],
                        },
                    },
                },
                "required": ["assignments"],
            },
        ),
    ]


# ---------------------------------------------------------------------------
# Toolkit Implementation
# ---------------------------------------------------------------------------


class LifeTrackerToolkit:
    """Allowlisted, Pydantic-validated SQLite toolkit for Gemini Function Calling."""

    def __init__(self, conn: aiosqlite.Connection, tz_name: str = "Europe/Bratislava") -> None:
        self.conn = conn
        self.tz_name = tz_name
        self._handlers = {
            "get_project_summary": (GetProjectSummaryInput, self._get_project_summary),
            "get_category_breakdown": (GetCategoryBreakdownInput, self._get_category_breakdown),
            "get_workload_and_garmin_trend": (
                GetWorkloadTrendInput,
                self._get_workload_and_garmin_trend,
            ),
            "get_day_details": (GetDayDetailsInput, self._get_day_details),
            "save_known_place": (SaveKnownPlaceInput, self._save_known_place),
            "create_project": (CreateProjectInput, self._create_project),
            "propose_work_entries": (ProposeWorkEntriesInput, self._propose_work_entries),
            "confirm_daily_review": (ConfirmDailyReviewInput, self._confirm_daily_review),
            "apply_weekly_categorization": (
                ApplyWeeklyCategorizationInput,
                self._apply_weekly_categorization,
            ),
        }

    def get_gemini_tool_declarations(self) -> list[types.FunctionDeclaration]:
        """Return Gemini tool declarations for this toolkit."""
        return get_gemini_tool_declarations()

    async def execute_tool(self, name: str, args: dict[str, Any] | None) -> dict[str, Any]:
        """Validate arguments with Pydantic and execute an allowlisted tool."""
        entry = self._handlers.get(name)
        if entry is None:
            return {"ok": False, "error": f"Tool '{name}' is not allowlisted."}

        model_cls, handler = entry
        try:
            validated = model_cls.model_validate(args or {})
        except ValidationError as exc:
            return {"ok": False, "error": f"Validation error: {exc.errors()}"}

        try:
            result = await handler(validated)
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}

        return {"ok": True, **result}

    # --- Helpers ---

    async def _find_project(self, project_name: str) -> aiosqlite.Row | None:
        async with self.conn.execute(
            """
            SELECT p.id, p.name, p.domain_id, d.code AS domain_code
            FROM projects p
            JOIN domains d ON d.id = p.domain_id
            WHERE LOWER(p.name) = LOWER(?)
            """,
            (project_name.strip(),),
        ) as cur:
            return await cur.fetchone()

    async def _find_active_domain(self, domain_code: str) -> aiosqlite.Row | None:
        async with self.conn.execute(
            "SELECT id, code, display_name_sk FROM domains WHERE code = ? AND is_active = 1",
            (domain_code.strip(),),
        ) as cur:
            return await cur.fetchone()

    # --- Tool Handlers ---

    async def _get_project_summary(self, inp: GetProjectSummaryInput) -> dict[str, Any]:
        project = await self._find_project(inp.project_name)
        if project is None:
            raise ValueError(f"Project '{inp.project_name}' was not found.")

        async with self.conn.execute(
            """
            SELECT w.status,
                   w.location_type,
                   w.duration_minutes,
                   w.distance_km,
                   c.code AS category_code,
                   c.display_name_sk AS category_name_sk
            FROM work_entries w
            LEFT JOIN work_categories c ON c.id = w.category_id
            WHERE w.project_id = ?
              AND w.local_date BETWEEN ? AND ?
            """,
            (project["id"], inp.date_from, inp.date_to),
        ) as cur:
            rows = await cur.fetchall()

        confirmed_min = 0
        draft_min = 0
        confirmed_distance_km = 0.0
        draft_distance_km = 0.0
        by_category_min: dict[str, int] = defaultdict(int)
        by_location_min: dict[str, int] = defaultdict(int)

        for row in rows:
            mins = int(row["duration_minutes"])
            dist_km = float(row["distance_km"] or 0.0)
            if row["status"] == "confirmed":
                confirmed_min += mins
                confirmed_distance_km += dist_km
                cat_label = row["category_name_sk"] or "Nezaradené"
                by_category_min[cat_label] += mins
                by_location_min[row["location_type"]] += mins
            elif row["status"] == "draft":
                draft_min += mins
                draft_distance_km += dist_km

        return {
            "project": project["name"],
            "domain_code": project["domain_code"],
            "date_from": inp.date_from,
            "date_to": inp.date_to,
            "confirmed_hours": round(confirmed_min / 60.0, 2),
            "draft_hours": round(draft_min / 60.0, 2),
            "total_distance_km": round(confirmed_distance_km, 2),
            "draft_distance_km": round(draft_distance_km, 2),
            "by_category": {k: round(v / 60.0, 2) for k, v in sorted(by_category_min.items())},
            "by_location_type": {k: round(v / 60.0, 2) for k, v in sorted(by_location_min.items())},
        }

    async def _get_category_breakdown(self, inp: GetCategoryBreakdownInput) -> dict[str, Any]:
        clauses = ["w.local_date BETWEEN ? AND ?", "w.status = 'confirmed'"]
        params: list[Any] = [inp.date_from, inp.date_to]

        if inp.domain_code:
            clauses.append("d.code = ?")
            params.append(inp.domain_code.strip())

        if inp.project_name:
            project = await self._find_project(inp.project_name)
            if project is None:
                raise ValueError(f"Project '{inp.project_name}' was not found.")
            clauses.append("w.project_id = ?")
            params.append(project["id"])

        sql = f"""
            SELECT d.code AS domain_code,
                   d.display_name_sk AS domain_name_sk,
                   c.code AS category_code,
                   COALESCE(c.display_name_sk, 'Nezaradené') AS category_name_sk,
                   SUM(w.duration_minutes) AS total_min
            FROM work_entries w
            JOIN domains d ON d.id = w.domain_id
            LEFT JOIN work_categories c ON c.id = w.category_id
            WHERE {' AND '.join(clauses)}
            GROUP BY d.code, d.display_name_sk, c.code, COALESCE(c.display_name_sk, 'Nezaradené')
            ORDER BY total_min DESC
        """
        async with self.conn.execute(sql, tuple(params)) as cur:
            rows = await cur.fetchall()

        items = [
            {
                "domain_code": r["domain_code"],
                "domain_name_sk": r["domain_name_sk"],
                "category_code": r["category_code"],
                "category_name_sk": r["category_name_sk"],
                "hours": round(int(r["total_min"]) / 60.0, 2),
            }
            for r in rows
        ]
        total_hours = round(sum(int(r["total_min"]) for r in rows) / 60.0, 2)
        return {
            "date_from": inp.date_from,
            "date_to": inp.date_to,
            "total_confirmed_hours": total_hours,
            "breakdown": items,
        }

    async def _get_workload_and_garmin_trend(self, inp: GetWorkloadTrendInput) -> dict[str, Any]:
        today_local = datetime.now(ZoneInfo(self.tz_name)).date().isoformat()
        trends = await compute_workload_and_recovery_trends(
            self.conn,
            as_of_date=today_local,
            tz_name=self.tz_name,
            days=inp.days,
        )
        return {"trend": trends}

    async def _get_day_details(self, inp: GetDayDetailsInput) -> dict[str, Any]:
        async with self.conn.execute(
            """
            SELECT ls.segment_type, ls.started_at, ls.ended_at, ls.duration_minutes,
                   ls.center_lat, ls.center_lon, ls.resolved_address, ls.distance_km,
                   kp.name AS known_place_name, kp.place_type,
                   p.name AS default_project_name
            FROM location_segments ls
            LEFT JOIN known_places kp ON kp.id = ls.known_place_id
            LEFT JOIN projects p ON p.id = kp.default_project_id
            WHERE ls.local_date = ?
            ORDER BY ls.started_at ASC
            """,
            (inp.local_date,),
        ) as cur:
            seg_rows = await cur.fetchall()

        location_segments: list[dict[str, Any]] = []
        ignored_personal_count = 0
        for row in seg_rows:
            if row["segment_type"] == "stay" and row["place_type"] == "personal":
                ignored_personal_count += 1
                continue
            location_segments.append(
                sanitize_value(
                    {
                        "segment_type": row["segment_type"],
                        "started_at": row["started_at"],
                        "ended_at": row["ended_at"],
                        "started_local": _to_local_hhmm(row["started_at"], self.tz_name),
                        "ended_local": _to_local_hhmm(row["ended_at"], self.tz_name),
                        "duration_minutes": row["duration_minutes"],
                        "center_lat": row["center_lat"],
                        "center_lon": row["center_lon"],
                        "known_place_name": row["known_place_name"],
                        "place_type": row["place_type"],
                        "default_project_name": row["default_project_name"],
                        "resolved_address": row["resolved_address"],
                        "distance_km": row["distance_km"],
                    }
                )
            )

        pc_summary = sanitize_value(
            await summarize_day_pc(self.conn, inp.local_date, tz_name=self.tz_name)
        )

        async with self.conn.execute(
            """
            SELECT w.id, d.code AS domain_code, p.name AS project_name,
                   c.code AS category_code, c.display_name_sk AS category_name_sk,
                   w.location_type, w.device_source, w.started_at, w.ended_at,
                   w.duration_minutes, w.distance_km, w.estimation_method, w.status, w.notes
            FROM work_entries w
            JOIN domains d ON d.id = w.domain_id
            LEFT JOIN projects p ON p.id = w.project_id
            LEFT JOIN work_categories c ON c.id = w.category_id
            WHERE w.local_date = ?
            ORDER BY w.id ASC
            """,
            (inp.local_date,),
        ) as cur:
            work_rows = [
                {
                    "id": r["id"],
                    "domain_code": r["domain_code"],
                    "project_name": r["project_name"],
                    "category_code": r["category_code"],
                    "category_name_sk": r["category_name_sk"],
                    "location_type": r["location_type"],
                    "device_source": r["device_source"],
                    "started_at": r["started_at"],
                    "ended_at": r["ended_at"],
                    "started_local": _to_local_hhmm(r["started_at"], self.tz_name),
                    "ended_local": _to_local_hhmm(r["ended_at"], self.tz_name),
                    "duration_minutes": r["duration_minutes"],
                    "hours": round(int(r["duration_minutes"]) / 60.0, 2),
                    "distance_km": r["distance_km"],
                    "estimation_method": r["estimation_method"],
                    "status": r["status"],
                    "notes": r["notes"],
                }
                for r in await cur.fetchall()
            ]

        async with self.conn.execute(
            "SELECT * FROM garmin_metrics_daily WHERE calendar_date = ?",
            (inp.local_date,),
        ) as cur:
            garmin_row = await cur.fetchone()
            garmin_metrics = sanitize_value(dict(garmin_row)) if garmin_row is not None else None

        async with self.conn.execute(
            "SELECT status, ai_pace_note, confirmed_at FROM daily_reviews WHERE local_date = ?",
            (inp.local_date,),
        ) as cur:
            review_row = await cur.fetchone()
            review_state = dict(review_row) if review_row is not None else {"status": "pending"}

        return {
            "local_date": inp.local_date,
            "timezone": self.tz_name,
            "location_segments": location_segments,
            "ignored_personal_stays_count": ignored_personal_count,
            "pc_summary": pc_summary,
            "work_entries": work_rows,
            "garmin_metrics": garmin_metrics,
            "daily_review": review_state,
        }

    async def _save_known_place(self, inp: SaveKnownPlaceInput) -> dict[str, Any]:
        default_project_id: int | None = None
        if inp.default_project_name:
            project = await self._find_project(inp.default_project_name)
            if project is None:
                raise ValueError(
                    f"Default project '{inp.default_project_name}' does not exist. "
                    "Call create_project first."
                )
            default_project_id = int(project["id"])

        now = _now_utc_iso()
        clean_name = sanitize_text(inp.name, max_len=120)
        await self.conn.execute(
            """
            INSERT INTO known_places (
                name, place_type, lat, lon, radius_m, default_project_id, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(name) DO UPDATE SET
                place_type = excluded.place_type,
                lat = excluded.lat,
                lon = excluded.lon,
                radius_m = excluded.radius_m,
                default_project_id = COALESCE(excluded.default_project_id, known_places.default_project_id),
                updated_at = excluded.updated_at
            """,
            (
                clean_name,
                inp.place_type,
                inp.lat,
                inp.lon,
                inp.radius_m,
                default_project_id,
                now,
                now,
            ),
        )
        await self.conn.commit()
        return {
            "name": clean_name,
            "place_type": inp.place_type,
            "lat": inp.lat,
            "lon": inp.lon,
            "radius_m": inp.radius_m,
            "default_project_name": inp.default_project_name,
        }

    async def _create_project(self, inp: CreateProjectInput) -> dict[str, Any]:
        domain = await self._find_active_domain(inp.domain_code)
        if domain is None:
            raise ValueError(f"Active domain '{inp.domain_code}' does not exist.")

        clean_name = sanitize_text(inp.name, max_len=120)
        existing = await self._find_project(clean_name)
        if existing is not None:
            return {
                "created": False,
                "project_id": int(existing["id"]),
                "name": existing["name"],
                "domain_code": existing["domain_code"],
            }

        now = _now_utc_iso()
        clean_client = sanitize_text(inp.client_name, max_len=120) if inp.client_name else None
        clean_keywords = [sanitize_text(kw, max_len=60) for kw in inp.keywords if kw.strip()]
        clean_notes = sanitize_text(inp.notes, max_len=600) if inp.notes else None
        cursor = await self.conn.execute(
            """
            INSERT INTO projects (
                domain_id, name, client_name, status, keywords_json, notes, created_at, updated_at
            ) VALUES (?, ?, ?, 'active', ?, ?, ?, ?)
            """,
            (
                domain["id"],
                clean_name,
                clean_client,
                json.dumps(clean_keywords, ensure_ascii=False),
                clean_notes,
                now,
                now,
            ),
        )
        await self.conn.commit()
        return {
            "created": True,
            "project_id": cursor.lastrowid,
            "name": clean_name,
            "domain_code": domain["code"],
            "notes": clean_notes,
        }

    async def _propose_work_entries(self, inp: ProposeWorkEntriesInput) -> dict[str, Any]:
        resolved_rows: list[dict[str, Any]] = []
        for idx, item in enumerate(inp.entries):
            domain = await self._find_active_domain(item.domain_code)
            if domain is None:
                raise ValueError(f"Entry {idx}: active domain '{item.domain_code}' does not exist.")

            project_id: int | None = None
            resolved_project_name: str | None = None
            if item.project_name:
                project = await self._find_project(item.project_name)
                if project is None:
                    raise ValueError(
                        f"Entry {idx}: project '{item.project_name}' does not exist. "
                        "Call create_project first."
                    )
                project_id = int(project["id"])
                resolved_project_name = project["name"]

            category_id: int | None = None
            if item.category_code:
                async with self.conn.execute(
                    "SELECT id FROM work_categories WHERE code = ?",
                    (item.category_code.strip().lower(),),
                ) as cur:
                    cat_row = await cur.fetchone()
                if cat_row is None:
                    raise ValueError(
                        f"Entry {idx}: category_code '{item.category_code}' does not exist. "
                        "Omit category_code during the week."
                    )
                category_id = int(cat_row["id"])

            resolved_rows.append(
                {
                    "domain_id": int(domain["id"]),
                    "domain_code": domain["code"],
                    "project_id": project_id,
                    "project_name": resolved_project_name,
                    "category_id": category_id,
                    "category_code": item.category_code,
                    "location_type": item.location_type,
                    "device_source": item.device_source,
                    "started_at": item.started_at,
                    "ended_at": item.ended_at,
                    "duration_minutes": item.duration_minutes,
                    "distance_km": round(item.distance_km, 2) if item.distance_km is not None else None,
                    "estimation_method": item.estimation_method,
                    "notes": item.notes.strip(),
                }
            )

        now = _now_utc_iso()
        # Safety invariant: ONLY remove existing draft rows for this single local_date.
        await self.conn.execute(
            "DELETE FROM work_entries WHERE local_date = ? AND status = 'draft'",
            (inp.local_date,),
        )

        inserted_ids: list[int] = []
        for row in resolved_rows:
            cur = await self.conn.execute(
                """
                INSERT INTO work_entries (
                    local_date, domain_id, project_id, category_id, location_type,
                    device_source, started_at, ended_at, duration_minutes, distance_km,
                    estimation_method, status, notes, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'draft', ?, ?, ?)
                """,
                (
                    inp.local_date,
                    row["domain_id"],
                    row["project_id"],
                    row["category_id"],
                    row["location_type"],
                    row["device_source"],
                    row["started_at"],
                    row["ended_at"],
                    row["duration_minutes"],
                    row["distance_km"],
                    row["estimation_method"],
                    row["notes"],
                    now,
                    now,
                ),
            )
            if cur.lastrowid is not None:
                inserted_ids.append(int(cur.lastrowid))

        await self.conn.execute(
            """
            INSERT INTO daily_reviews (local_date, status, updated_at)
            VALUES (?, 'draft_proposed', ?)
            ON CONFLICT(local_date) DO UPDATE SET
                status = CASE
                    WHEN daily_reviews.status IN ('confirmed', 'exported') THEN daily_reviews.status
                    ELSE 'draft_proposed'
                END,
                updated_at = excluded.updated_at
            """,
            (inp.local_date, now),
        )
        await self.conn.commit()

        total_min = sum(r["duration_minutes"] for r in resolved_rows)
        return {
            "local_date": inp.local_date,
            "draft_count": len(inserted_ids),
            "total_draft_hours": round(total_min / 60.0, 2),
            "drafts": [
                {
                    "id": entry_id,
                    "domain_code": r["domain_code"],
                    "project_name": r["project_name"],
                    "location_type": r["location_type"],
                    "hours": round(r["duration_minutes"] / 60.0, 2),
                    "distance_km": r["distance_km"],
                    "estimation_method": r["estimation_method"],
                    "notes": r["notes"],
                }
                for entry_id, r in zip(inserted_ids, resolved_rows, strict=True)
            ],
        }

    async def _confirm_daily_review(self, inp: ConfirmDailyReviewInput) -> dict[str, Any]:
        now = _now_utc_iso()
        cur = await self.conn.execute(
            """
            UPDATE work_entries
            SET status = 'confirmed', updated_at = ?
            WHERE local_date = ? AND status = 'draft'
            """,
            (now, inp.local_date),
        )
        newly_confirmed = cur.rowcount or 0

        async with self.conn.execute(
            """
            SELECT COUNT(*) AS cnt, COALESCE(SUM(duration_minutes), 0) AS total_min
            FROM work_entries
            WHERE local_date = ? AND status = 'confirmed'
            """,
            (inp.local_date,),
        ) as sum_cur:
            totals = await sum_cur.fetchone()

        await self.conn.execute(
            """
            INSERT INTO daily_reviews (local_date, status, ai_pace_note, confirmed_at, updated_at)
            VALUES (?, 'confirmed', ?, ?, ?)
            ON CONFLICT(local_date) DO UPDATE SET
                status = 'confirmed',
                ai_pace_note = COALESCE(excluded.ai_pace_note, daily_reviews.ai_pace_note),
                confirmed_at = COALESCE(daily_reviews.confirmed_at, excluded.confirmed_at),
                updated_at = excluded.updated_at
            """,
            (inp.local_date, inp.ai_pace_note, now, now),
        )
        await self.conn.commit()

        return {
            "local_date": inp.local_date,
            "status": "confirmed",
            "newly_confirmed_count": newly_confirmed,
            "total_confirmed_count": int(totals["cnt"]),
            "total_confirmed_hours": round(int(totals["total_min"]) / 60.0, 2),
        }

    async def _apply_weekly_categorization(
        self, inp: ApplyWeeklyCategorizationInput
    ) -> dict[str, Any]:
        now = _now_utc_iso()
        created_categories: list[str] = []

        for new_cat in inp.new_categories:
            cur = await self.conn.execute(
                """
                INSERT OR IGNORE INTO work_categories (
                    code, display_name_sk, description, is_work, created_at
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (
                    new_cat.code,
                    new_cat.display_name_sk.strip(),
                    new_cat.description,
                    1 if new_cat.is_work else 0,
                    now,
                ),
            )
            if cur.rowcount and cur.rowcount > 0:
                created_categories.append(new_cat.code)

        async with self.conn.execute("SELECT id, code FROM work_categories") as cur:
            cat_map = {row["code"]: int(row["id"]) for row in await cur.fetchall()}

        missing_categories = sorted(
            {a.category_code for a in inp.assignments if a.category_code not in cat_map}
        )
        if missing_categories:
            await self.conn.rollback()
            raise ValueError(f"Unknown category codes: {', '.join(missing_categories)}")

        updated_count = 0
        missing_entry_ids: list[int] = []
        for assignment in inp.assignments:
            cat_id = cat_map[assignment.category_code]
            cur = await self.conn.execute(
                "UPDATE work_entries SET category_id = ?, updated_at = ? WHERE id = ?",
                (cat_id, now, assignment.work_entry_id),
            )
            if cur.rowcount and cur.rowcount > 0:
                updated_count += cur.rowcount
            else:
                missing_entry_ids.append(assignment.work_entry_id)

        await self.conn.commit()
        return {
            "created_categories": created_categories,
            "updated_entries_count": updated_count,
            "missing_entry_ids": missing_entry_ids,
        }
