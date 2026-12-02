# 03 — Database Schema (LifeTracker)

## 1. Engine & Pragmas

- **Database:** SQLite 3 (single file `/data/lifetracker.db` in production, `./data/lifetracker.db` locally)
- **Required Connection Pragmas:**
  - `PRAGMA journal_mode = WAL;`
  - `PRAGMA synchronous = NORMAL;`
  - `PRAGMA foreign_keys = ON;`
  - `PRAGMA busy_timeout = 5000;`

---

## 2. Initial Migration (`app/db/migrations/001_init.sql`)

```sql
-- ============================================================================
-- 0. MIGRATION TRACKING
-- ============================================================================
CREATE TABLE IF NOT EXISTS schema_migrations (
    version         TEXT PRIMARY KEY,
    applied_at      TEXT NOT NULL
);

-- ============================================================================
-- 1. RAW TELEMETRY LAYER (Immutable Sensor Truth)
-- ============================================================================

-- Raw GPS points ingested from Overland (iPhone)
CREATE TABLE IF NOT EXISTS raw_gps_points (
    id                      INTEGER PRIMARY KEY AUTOINCREMENT,
    device_id               TEXT NOT NULL,                  -- Always 'iphone'
    recorded_at             TEXT NOT NULL,                  -- UTC ISO-8601
    local_date              TEXT NOT NULL,                  -- YYYY-MM-DD (Europe/Bratislava)
    lat                     REAL NOT NULL,
    lon                     REAL NOT NULL,
    horizontal_accuracy_m   REAL,
    speed_mps               REAL,
    altitude_m              REAL,
    battery_level           REAL,
    motion_json             TEXT,                           -- e.g. '["driving"]' or '["stationary"]'
    wifi_ssid               TEXT,
    received_at             TEXT NOT NULL,
    UNIQUE(device_id, recorded_at)
);

CREATE INDEX IF NOT EXISTS idx_raw_gps_local_date ON raw_gps_points(local_date, recorded_at);

-- Raw PC activity intervals synced from ActivityWatch (Win 11 desktop & Win 10 laptop)
CREATE TABLE IF NOT EXISTS raw_pc_events (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    device_id           TEXT NOT NULL,                      -- 'pc-home' | 'laptop-field'
    bucket_type         TEXT NOT NULL,                      -- 'window' | 'afk' | 'web'
    started_at          TEXT NOT NULL,                      -- UTC ISO-8601
    duration_seconds    REAL NOT NULL,
    local_date          TEXT NOT NULL,                      -- YYYY-MM-DD (Europe/Bratislava)
    app_name            TEXT,                               -- e.g. 'Siemens.Automation.Portal.exe'
    window_title        TEXT,                               -- Raw title (sanitized before LLM use)
    url                 TEXT,                               -- Optional Chrome browser URL
    is_afk              INTEGER NOT NULL DEFAULT 0,         -- 1 if AFK, 0 if active
    received_at         TEXT NOT NULL,
    UNIQUE(device_id, bucket_type, started_at)
);

CREATE INDEX IF NOT EXISTS idx_raw_pc_date_device ON raw_pc_events(local_date, device_id, started_at);

-- Full-depth raw Garmin Connect Personal API JSON payloads (preserves everything for future mining)
CREATE TABLE IF NOT EXISTS garmin_raw_daily (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    calendar_date       TEXT NOT NULL,                      -- YYYY-MM-DD
    endpoint_type       TEXT NOT NULL,                      -- 'daily_summary' | 'body_battery' | 'stress' | 'sleep' | 'hrv' | 'heart_rate' | 'steps' | 'spo2' | 'activities'
    payload_json        TEXT NOT NULL,                      -- Complete raw JSON response
    fetched_at          TEXT NOT NULL,
    UNIQUE(calendar_date, endpoint_type)
);

CREATE INDEX IF NOT EXISTS idx_garmin_raw_date ON garmin_raw_daily(calendar_date);

-- Extracted key daily Garmin metrics for fast 7-14 day burnout/recovery trend queries
CREATE TABLE IF NOT EXISTS garmin_metrics_daily (
    calendar_date               TEXT PRIMARY KEY,           -- YYYY-MM-DD
    sleep_duration_min          INTEGER,
    sleep_score                 INTEGER,
    deep_sleep_min              INTEGER,
    rem_sleep_min               INTEGER,
    sleep_end_at                TEXT,                       -- UTC/local ISO-8601 wake-up timestamp (for morning catch-up)
    body_battery_morning_max    INTEGER,                    -- Highest morning charged value
    body_battery_min            INTEGER,                    -- Lowest value reached during the day
    body_battery_charged        INTEGER,
    body_battery_drained        INTEGER,
    stress_avg                  INTEGER,
    stress_max                  INTEGER,
    stress_high_min             INTEGER,                    -- Minutes in high stress
    hrv_last_night_avg          REAL,
    hrv_status                  TEXT,                       -- e.g. 'BALANCED', 'LOW', 'UNBALANCED'
    resting_hr                  INTEGER,
    steps                       INTEGER,
    active_minutes              INTEGER,
    activities_count            INTEGER DEFAULT 0,
    activities_summary          TEXT,                       -- Short text summary of workouts
    updated_at                  TEXT NOT NULL
);

-- ============================================================================
-- 2. REFERENCE & SELF-LEARNING MEMORY TABLES
-- ============================================================================

-- Extensible top-level project domains (seeded initially with client_work & personal_projects)
CREATE TABLE IF NOT EXISTS domains (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    code                TEXT NOT NULL UNIQUE,               -- 'client_work' | 'personal_projects'
    display_name_sk     TEXT NOT NULL,                      -- 'Pracovné projekty' | 'Osobné projekty'
    description         TEXT,
    is_active           INTEGER NOT NULL DEFAULT 1,
    sort_order          INTEGER NOT NULL DEFAULT 100,
    created_at          TEXT NOT NULL
);

-- Projects (e.g., 'Dolný Kubín', 'Dubaj', 'LifeTracker')
CREATE TABLE IF NOT EXISTS projects (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    domain_id           INTEGER NOT NULL REFERENCES domains(id),
    name                TEXT NOT NULL UNIQUE,
    client_name         TEXT,
    status              TEXT NOT NULL DEFAULT 'active',     -- 'active' | 'completed' | 'archived'
    keywords_json       TEXT DEFAULT '[]',                  -- Optional window-title matching hints
    notes               TEXT,
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL
);

-- Self-learning known locations (populated automatically via evening Q&A — no manual geofences)
CREATE TABLE IF NOT EXISTS known_places (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    name                TEXT NOT NULL UNIQUE,               -- e.g. 'Domov', 'Dolný Kubín - Zákazník X', 'Plaváreň'
    place_type          TEXT NOT NULL DEFAULT 'client_site',-- 'client_site' | 'home' | 'office' | 'personal' | 'other'
    lat                 REAL NOT NULL,
    lon                 REAL NOT NULL,
    radius_m            INTEGER NOT NULL DEFAULT 200,
    address_text        TEXT,
    default_project_id  INTEGER REFERENCES projects(id) ON DELETE SET NULL,
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL
);

-- Local cache for OpenStreetMap Nominatim reverse geocoding (rounded to ~110m grid)
CREATE TABLE IF NOT EXISTS geocoding_cache (
    lat_grid            REAL NOT NULL,                      -- round(lat, 3) (~110m)
    lon_grid            REAL NOT NULL,
    display_name        TEXT,
    city                TEXT,
    road                TEXT,
    raw_json            TEXT,
    cached_at           TEXT NOT NULL,
    PRIMARY KEY (lat_grid, lon_grid)
);

-- Adaptive work categories (starts empty; populated & consolidated via Sunday AI review + user approval)
CREATE TABLE IF NOT EXISTS work_categories (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    code                TEXT NOT NULL UNIQUE,               -- e.g. 'hardware_wiring', 'plc_programming'
    display_name_sk     TEXT NOT NULL,                      -- e.g. 'Zapájanie HW', 'PLC programovanie'
    description         TEXT,
    is_work             INTEGER NOT NULL DEFAULT 1,         -- 1 = counts toward workload/burnout
    sort_order          INTEGER NOT NULL DEFAULT 100,
    created_at          TEXT NOT NULL
);

-- ============================================================================
-- 3. DERIVED SEGMENTS & STRUCTURED WORK LEDGER
-- ============================================================================

-- Computed stay-points and travel segments derived daily from raw_gps_points
CREATE TABLE IF NOT EXISTS location_segments (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    local_date          TEXT NOT NULL,                      -- YYYY-MM-DD
    segment_type        TEXT NOT NULL,                      -- 'stay' | 'travel'
    started_at          TEXT NOT NULL,                      -- UTC ISO-8601
    ended_at            TEXT NOT NULL,                      -- UTC ISO-8601
    duration_minutes    INTEGER NOT NULL,
    center_lat          REAL,
    center_lon          REAL,
    known_place_id      INTEGER REFERENCES known_places(id) ON DELETE SET NULL,
    resolved_address    TEXT,
    distance_km         REAL,                               -- Populated for 'travel' segments
    created_at          TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_loc_segments_date ON location_segments(local_date, started_at);

-- Final structured work ledger (supports exact sensor blocks & fuzzy AI splits; category_id nullable until Sunday clustering)
CREATE TABLE IF NOT EXISTS work_entries (
    id                      INTEGER PRIMARY KEY AUTOINCREMENT,
    local_date              TEXT NOT NULL,                      -- YYYY-MM-DD
    domain_id               INTEGER NOT NULL REFERENCES domains(id),
    project_id              INTEGER REFERENCES projects(id) ON DELETE SET NULL,
    category_id             INTEGER REFERENCES work_categories(id) ON DELETE SET NULL,
    location_type           TEXT NOT NULL DEFAULT 'remote',     -- 'onsite' | 'remote' | 'travel' | 'other'
    device_source           TEXT NOT NULL DEFAULT 'combined',   -- 'gps' | 'pc-home' | 'laptop-field' | 'combined' | 'manual'
    started_at              TEXT,                               -- Optional (NULL allowed for fuzzy time splits)
    ended_at                TEXT,                               -- Optional (NULL allowed for fuzzy time splits)
    duration_minutes        INTEGER NOT NULL CHECK (duration_minutes > 0),
    estimation_method       TEXT NOT NULL DEFAULT 'exact_sensor',-- 'exact_sensor' | 'fuzzy_split' | 'manual'
    is_billable             INTEGER,                            -- Optional / NULL in V1 (reserved for future use)
    status                  TEXT NOT NULL DEFAULT 'draft',      -- 'draft' | 'confirmed'
    notes                   TEXT,                               -- Short Slovak description of work done
    exported_to_gdrive_at   TEXT,                               -- Set per entry when appended to Google Sheet
    created_at              TEXT NOT NULL,
    updated_at              TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_work_entries_date ON work_entries(local_date, status);
CREATE INDEX IF NOT EXISTS idx_work_entries_domain ON work_entries(domain_id, local_date);
CREATE INDEX IF NOT EXISTS idx_work_entries_project ON work_entries(project_id, category_id, local_date);

-- ============================================================================
-- 4. EVENING REVIEW STATE & CONVERSATION MEMORY
-- ============================================================================

-- Tracks the 20:30 evening review lifecycle, morning Garmin catch-up, and Google Drive export status
CREATE TABLE IF NOT EXISTS daily_reviews (
    local_date                  TEXT PRIMARY KEY,               -- YYYY-MM-DD
    status                      TEXT NOT NULL DEFAULT 'pending',-- 'pending' | 'awaiting_reply' | 'draft_proposed' | 'confirmed' | 'exported'
    ai_summary_text             TEXT,
    ai_pace_note                TEXT,                           -- Burnout/recovery observation for the day
    trend_snapshot_json         TEXT,                           -- Auto-computed 7-14d trend JSON fed to Gemini
    morning_followup_sent_at    TEXT,                           -- Prevents duplicate morning wake-up catch-ups
    confirmed_at                TEXT,
    exported_to_gdrive_at       TEXT,
    updated_at                  TEXT NOT NULL
);

-- Rolling Telegram conversation memory (persists context across container restarts)
CREATE TABLE IF NOT EXISTS conversation_messages (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    local_date          TEXT NOT NULL,                      -- YYYY-MM-DD
    role                TEXT NOT NULL,                      -- 'user' | 'assistant'
    message_type        TEXT NOT NULL DEFAULT 'text',       -- 'text' | 'voice' | 'review_prompt'
    content             TEXT NOT NULL,
    created_at          TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_conv_messages_recent ON conversation_messages(created_at DESC);
```

---

## 3. Initial Seed Data (`domains` only)

Run idempotently (`INSERT OR IGNORE`) immediately after applying `001_init.sql`:

### Default `domains`

| `code` | `display_name_sk` | `description` | `sort_order` |
| :--- | :--- | :--- | :--- |
| `client_work` | Pracovné projekty | Client-facing engineering, commissioning, programming, and onsite travel | 10 |
| `personal_projects` | Osobné projekty | Personal engineering and software projects (e.g., LifeTracker) | 20 |

> **Organic Growth:** `work_categories` and `projects` intentionally start **empty** in V1. Projects are created organically during Telegram conversations, and `work_categories` are proposed and refined during Sunday evening reflections (`apply_weekly_categorization`).

---

## 4. Data Retention & Disk Hygiene (1 GB RAM / Oracle Disk)

- **Raw GPS & Raw PC Events:** Compact and lightweight in SQLite (typically < 150 MB/year for 1 user). Keep indefinitely in V1; add optional pruning only if DB exceeds 1 GB.
- **Conversation Messages:** Keep full history in SQLite, but load only the last 12 messages (or today's session) into Gemini's prompt context to keep token costs minimal.
- **Garmin Raw JSON:** Retain full raw payloads permanently (`garmin_raw_daily`) so any future metric extraction or sprint can backfill `garmin_metrics_daily` offline without re-calling Garmin APIs.
