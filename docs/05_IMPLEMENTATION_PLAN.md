# 05 — Phased Implementation & Deployment Plan (LifeTracker)

> **Execution Strategy for Google Antigravity:** Work strictly phase by phase. Before coding each external integration, verify up-to-date library documentation (`google-genai`, `python-telegram-bot`, `fastapi`, `garmin-connect-personal-api-python`). After completing each phase, run `pytest`, verify acceptance criteria, and create a clean Git commit pushed to the private GitHub repository.

---

## Target Repository Structure

```text
LifeTracker/
├── GEMINI.md
├── .gitignore
├── .env.example
├── docker-compose.yml
├── Dockerfile
├── Caddyfile
├── pyproject.toml
├── docs/
│   ├── 01_PRODUCT_SPEC.md
│   ├── 02_ARCHITECTURE_SECURITY.md
│   ├── 03_DATABASE_SCHEMA.md
│   ├── 04_INTEGRATIONS_SPEC.md
│   └── 05_IMPLEMENTATION_PLAN.md
├── app/
│   ├── main.py                      # Single asyncio entrypoint (FastAPI + Telegram + Scheduler)
│   ├── config.py                    # Pydantic Settings from .env
│   ├── db/
│   │   ├── connection.py            # SQLite WAL connection + migration runner
│   │   ├── migrations/
│   │   │   └── 001_init.sql
│   │   └── seed.py                  # Default domains (client_work & personal_projects)
│   ├── api/
│   │   ├── auth.py                  # Constant-time per-device Bearer token auth + rate limiter
│   │   └── ingest.py                # Write-only POST /ingest/gps, POST /ingest/pc, GET /health
│   ├── services/
│   │   ├── location_processor.py    # Stay-point clustering, travel segments, cached OSM Nominatim
│   │   ├── pc_summarizer.py         # Per-device ActivityWatch session & late-night aggregation
│   │   ├── garmin_sync.py           # Garmin Connect Personal API raw + metrics sync
│   │   ├── trend_analyzer.py        # Auto-computed 7-day & 14-day workload + recovery trends
│   │   └── gdrive_exporter.py       # Google Sheets, daily MD/JSON, sqlite3.backup() gzip upload
│   ├── ai/
│   │   ├── sanitizer.py             # Control-char stripping, truncation (120 chars), XML wrapping
│   │   ├── tools.py                 # Strictly typed Pydantic read/write/draft/confirm tools
│   │   └── agent.py                 # Gemini 4 Hydrogen (google-genai) text + native audio engine
│   ├── bot/
│   │   └── telegram_bot.py          # Long Polling bot, whitelist guard, commands & chat handler
│   └── scheduler/
│       └── jobs.py                  # APScheduler (06-11 wake-up catch-up, 09:00, 20:15, 20:30, 02:30, Sun 19:00)
├── clients/
│   └── windows_aw_sync/
│       ├── aw_sync.py               # Standalone ActivityWatch sync script (Win 10 & Win 11 + Chrome)
│       ├── install_task.ps1         # 1-command Windows Task Scheduler setup script
│       └── README.md                # Quick setup instructions for pc-home & laptop-field
├── scripts/
│   ├── generate_tokens.py           # Generates secure 256-bit device tokens
│   └── gdrive_auth_setup.py         # Interactive one-time OAuth2 token generator on Win 11
└── tests/
    ├── test_smoke.py
    ├── test_ingest_security.py
    ├── test_location_processor.py
    ├── test_pc_and_garmin.py
    ├── test_sanitizer_prompt_defense.py
    ├── test_ai_tools.py
    ├── test_agent_bot_scheduler.py
    └── test_trend_analyzer.py
```

---

## Phase 0 — Repository Bootstrap, Git & Environment Setup (Completed)

### Tasks

- Clean and align `GEMINI.md` and `docs/01`–`05` with finalized product decisions (2-domain model, adaptive Sunday categorization, morning Garmin wake-up catch-up, Chrome `aw-watcher-web`).
- Initialize local Git repository (`main`) connected to `https://github.com/lokajmato/LifeTracker.git` and create a strict `.gitignore` excluding `.env`, `.local/`, `secrets/`, `data/`, `*.db`, `*.db-wal`, `*.db-shm`, `*.pem`, `*.key`, `__pycache__/`, `.venv/`, and local client configs.
- Store non-secret local SSH reference in gitignored `.local/server.md` pointing to the external SSH key path.
- Scaffold directory layout, `pyproject.toml` (Python 3.12+ pinned dependencies + `tzdata`), `.venv`, and `.env.example` with clear comments for every variable.
- Create `scripts/generate_tokens.py` to generate cryptographically secure 256-bit hex tokens for `iphone`, `pc-home`, and `laptop-field`.

### Acceptance Criteria

- Private GitHub repo has initial commit on `main`.
- `git status` confirms zero secrets, `.local/`, `.venv/`, or temp files are tracked.
- Smoke `pytest` passes 100%.

---

## Phase 1 — Core Backend, SQLite Database & Write-Only Ingest API (Completed)

### Tasks

- Implement `app/config.py` using `pydantic-settings`.
- Implement `app/db/connection.py`, `app/db/migrations/001_init.sql`, and idempotent `app/db/seed.py` (exact schema from `docs/03_DATABASE_SCHEMA.md`, including `domains`, nullable `category_id`, `morning_followup_sent_at`, and `exported_to_gdrive_at`).
- Implement `app/api/auth.py` (constant-time `hmac.compare_digest` token verification mapping token → strict `device_id`, plus lightweight in-memory rate limiting).
- Implement `app/api/ingest.py`:
  - `GET /health` → `{"status": "ok"}`
  - `POST /ingest/gps` → Overland GeoJSON validation (max 2 MB, max 2000 points), idempotent SQLite insert, exact response `{"result": "ok"}`.
  - `POST /ingest/pc` → ActivityWatch batch validation (max 5 MB, max 5000 events), idempotent SQLite insert.
  - Verify zero `GET` data-reading endpoints exist.
- Write `tests/test_ingest_security.py` covering valid ingest, duplicate idempotency, invalid/missing token 401, oversized payload rejection, and device-spoofing prevention.

### Acceptance Criteria

- `pytest tests/test_ingest_security.py` passes 100%.
- Commit & push Phase 1 to GitHub.

---

## Phase 2 — Telemetry Processors, Garmin Sync & Windows Client (Completed)

### Tasks

- Implement `app/services/location_processor.py`:
  - GPS noise filter (`horizontal_accuracy_m <= 150`), stay-point clustering (`150 m` / `>= 15 min`), Haversine matching against `known_places` (ignoring `place_type='personal'` in work prompts), cached OpenStreetMap Nominatim lookup (1 req/sec polite limit), travel segment distance & duration calculation.
- Implement `app/services/pc_summarizer.py`:
  - Aggregates `raw_pc_events` by `device_id` (`pc-home` vs `laptop-field`), active vs AFK time, top apps/Chrome titles, and late-night work minutes (after 21:00 `Europe/Bratislava`).
- Implement `app/services/garmin_sync.py`:
  - Official Garmin Connect Personal API token exchange & data pull for all wellness/activity endpoints (`daily_summary`, `body_battery`, `stress`, `sleep`, `hrv`, `heart_rate`, `steps`, `spo2`, `activities`).
  - Store complete raw JSON in `garmin_raw_daily` + upsert parsed headline fields (including `sleep_end_at`) into `garmin_metrics_daily`, handling missing/partial endpoints gracefully.
- Implement `app/services/trend_analyzer.py`:
  - Auto-computes 7-day and 14-day rolling workload (across `domains`) + Garmin recovery trends (work hours, onsite/remote split, travel, late-night PC minutes, Body Battery baseline, Stress, Sleep, HRV).
- Install & configure ActivityWatch + Chrome `aw-watcher-web` on Windows 11 (`pc-home`), and build `clients/windows_aw_sync/aw_sync.py` + `install_task.ps1` + `README.md` (offline-resilient sync for both Windows 11 `pc-home` and Windows 10 `laptop-field`).
- Write unit tests (`tests/test_location_processor.py`, `tests/test_trend_analyzer.py`).

### Acceptance Criteria

- All Phase 2 unit tests pass.
- Windows sync client tested locally against local ActivityWatch (`localhost:5600`) and local FastAPI instance.
- Commit & push Phase 2 to GitHub.

---

## Phase 3 — Gemini 4 Hydrogen Agent, Prompt Defense & Telegram Bot (Completed)

### Tasks

- Implement `app/ai/sanitizer.py`:
  - Control-character removal, XML closing-tag stripping, 120-char truncation per untrusted telemetry string, `<untrusted_telemetry_data>` XML wrapper.
- Implement `app/ai/tools.py`:
  - All 9 strictly typed Pydantic read/write/draft/confirm tools defined in `docs/04_INTEGRATIONS_SPEC.md` (including `apply_weekly_categorization`; no raw SQL, no shell, no HTTP).
- Implement `app/ai/agent.py` using `google-genai`:
  - Model `gemini-4-hydrogen`, default `thinking_level="MEDIUM"` (`HIGH` for Sunday digest & adaptive categorization).
  - Never pass `thinking_budget`, `MINIMAL`, or custom `temperature`/`top_p`/`top_k`.
  - Native multimodal audio support for Telegram OGG/OPUS voice messages.
  - Bounded tool loop (max 6 tool calls per turn).
  - Slovak system prompt tuned as a calm, non-judgmental engineering partner supporting fuzzy time splitting, 2-domain tracking, ignoring free-time/procrastination in `work_entries`, and burnout early warnings.
- Implement `app/bot/telegram_bot.py` (`python-telegram-bot` v21+ Long Polling):
  - Strict `ALLOWED_TELEGRAM_USER_ID` silent-drop guard on all handlers.
  - Commands: `/today`, `/review`, `/week`, `/status` + freeform Slovak text & voice chat.
- Implement `app/scheduler/jobs.py` (APScheduler, `Europe/Bratislava`):
  - `06:00–11:00` every 15 min: Morning Garmin wake-up catch-up poller (fires once ~15–20 min after `sleep_end_at` when yesterday is unconfirmed, with `09:30` fallback).
  - `09:00` Garmin morning sync (sleep/HRV catch-up).
  - `20:15` Garmin evening sync + location clustering refresh.
  - `20:30` Daily evening review Telegram push.
  - `19:00` Sunday weekly deep-dive digest + adaptive categorization proposal (`thinking_level="HIGH"`).
- Wire everything into a single `asyncio` process in `app/main.py` via FastAPI lifespan.
- Write `tests/test_sanitizer_prompt_defense.py` and `tests/test_ai_tools.py`.

### Acceptance Criteria

- All unit tests pass, including prompt-injection payload sanitization tests.
- Local live smoke test: Telegram `/status`, `/review`, voice message fuzzy split, confirmation flow, and ad-hoc project query work end-to-end.
- Commit & push Phase 3 to GitHub.

---

## Phase 4 — Google Drive, Google Sheets & Safe SQLite Backups

### Tasks

- Implement `scripts/gdrive_auth_setup.py` for one-time interactive OAuth2 authorization on Windows 11 (generating `gdrive_token.json`).
- Implement `app/services/gdrive_exporter.py`:
  - Append newly confirmed `work_entries` (`exported_to_gdrive_at IS NULL`) to Google Sheet (`LifeTracker_Log`) idempotently.
  - Export daily Markdown + JSON snapshots to `/LifeTracker/Daily/YYYY-MM/`.
  - Create consistent atomic SQLite backup via `sqlite3.Connection.backup()`, gzip-compress, upload to `/LifeTracker/Backups/`, and prune backups older than 30 days.
- Schedule nightly export at `02:30` (`Europe/Bratislava`) in `app/scheduler/jobs.py`.

### Acceptance Criteria

- Manual test run exports sample confirmed entries to Google Sheet, creates Markdown/JSON snapshot, and uploads a valid `.db.gz` backup that restores cleanly.
- Commit & push Phase 4 to GitHub.

---

## Phase 5 — Oracle Cloud EU Server Audit, Dockerization & Live Deployment

### Tasks

- Create `Dockerfile` (`python:3.12-slim`, non-root user), `Caddyfile` (DuckDNS HTTPS + body size limits + `/ingest/*` & `/health` reverse proxy), and `docker-compose.yml` (`caddy` 128 MB cap + `lifetracker-app` 512 MB cap + log rotation + `/data` volume).
- **Mandatory Pre-Deploy Server Audit** (via user's existing local SSH key referenced in `.local/server.md`):
  - Inspect running containers (`docker ps -a`), ports (`ss -tulpn`), RAM/swap (`free -h`, `swapon --show`), and disk (`df -h`).
  - Present findings to the user and wait for explicit confirmation before cleaning up old sandbox containers.
- Prepare server host:
  - Ensure 2 GB swap file (`/swapfile`, `vm.swappiness=10`) is active.
  - Verify firewall / OCI Security List allows only TCP 22 (SSH key-only), 80, and 443.
  - Set up `/opt/lifetracker/`, deploy code (via `git pull`), place `.env` and `secrets/gdrive_token.json` (`chmod 600`).
- Start stack with `docker compose up -d --build` and verify:
  - `https://<subdomain>.duckdns.org/health` returns `{"status":"ok"}` with valid Let's Encrypt TLS certificate.
  - `docker stats --no-stream` confirms total container RAM is comfortably below 250 MB.
  - Telegram `/status` responds cleanly.
- Configure clients:
  - Point iPhone Overland to `https://<subdomain>.duckdns.org/ingest/gps` with `INGEST_TOKEN_IPHONE` and verify live GPS arrival.
  - Run `install_task.ps1` on Windows 11 (`pc-home`) and Windows 10 (`laptop-field`) and verify live PC sync in `/status`.

### Acceptance Criteria

- End-to-end live telemetry flowing from iPhone, both Windows PCs, and Garmin watch into Oracle SQLite.
- First 20:30 evening review (or morning wake-up catch-up) completed via Telegram and exported to Google Drive at 02:30.

---

## Phase 6 — First-Week Tuning (Iterative Follow-Up)

After 7 days of real usage:

- Review server RAM/swap stability (`free -h`, `docker stats`).
- Fine-tune stay-point radius/duration thresholds (e.g., factory halls with GPS drift) if needed.
- Optionally add Google Places API (New) `searchNearby` fallback (strict Pro `FieldMask`, cached in `geocoding_cache`) only if unmapped new client plants frequently need automatic company names on first visit.
- Refine Slovak AI tone, project keywords, and review the first Sunday adaptive categorization proposals.
