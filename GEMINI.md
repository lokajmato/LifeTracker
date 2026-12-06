# GEMINI.md — LifeTracker Project Guide & Baseline Architecture

This file serves as the **living baseline** for the **LifeTracker** project. It defines the initial architecture, technical conventions, hardware constraints, and security guardrails so Google Antigravity agents can build, test, and deploy consistently.

> **Living Document Principle:** The architectural choices below are the starting baseline—not permanent handcuffs. If a future feature or sprint conflicts with a baseline constraint (for example, outgrowing the 1 GB RAM server or adding a web dashboard), explain the trade-off clearly to the user, get confirmation, update this document (and relevant `docs/`), and proceed.

---

## 1. Project Overview

**LifeTracker** is a personal, self-hosted activity and energy tracking system built for a freelance industrial automation engineer. It automatically collects:

- **Location & trips** from iPhone (Overland, continuous/significant movement — no manual geofence setup),
- **PC activity** from two Windows machines (Windows 11 desktop at home + Windows 10 field laptop) via ActivityWatch (window, AFK, and Chrome `aw-watcher-web` extension),
- **Health & recovery telemetry** from Garmin watches via the official Garmin Connect Personal API (Body Battery, stress, HRV, sleep, heart rate, steps, activities).

Every evening at **20:30 (`Europe/Bratislava`)**, a Telegram AI companion powered by **Gemini 4 Hydrogen** conducts a terse, work-only review of the day's projects and hours (GPS + PC/Laptop anchors, omitting Garmin/rest chatter unless the user explicitly asks), supports **fuzzy time allocation** across projects via text or voice messages, answers ad-hoc analytical queries anytime, and exports structured summaries + backups to Google Drive.

If the user misses the 20:30 review (e.g., still onsite or asleep), the bot does not nag at night. Instead, it performs a **morning Garmin wake-up catch-up** (polling Garmin sleep every 15 minutes between 06:00–11:00 only when yesterday's review is unconfirmed, triggering once ~15–20 minutes after wake-up, with a 09:30 fallback).

Project time tracking uses **two extensible top-level domains** (`domains` table):
1. `client_work` (*Pracovné projekty*) — paid client projects, commissioning, programming, travel.
2. `personal_projects` (*Osobné projekty*) — personal engineering projects (such as developing LifeTracker).

Free time / personal places (`known_places.place_type = 'personal'`) and PC browsing/procrastination are excluded from `work_entries` so project totals stay clean, while raw GPS/PC/Garmin telemetry remains available for `/today`, `/inspect`, `/week`, and explicit queries. Five core activity categories (`work_categories`) are seeded out of the box (`montaz_zapajanie`, `ele_projekcia`, `it_development`, `priprava`, `cesta_presun`) for immediate work, preparation, and travel/km tagging (`work_entries.distance_km`), while additional categories can still be proposed during the Sunday 19:00 reflection (`thinking_level="HIGH"`) after user approval.

### Reference Documentation (Read Before Implementing)

- `docs/01_PRODUCT_SPEC.md` — Product behavior, 20:30 daily review + morning Garmin wake-up catch-up, fuzzy work splitting, 2-domain model & weekly adaptive categorization, burnout trend analysis, ad-hoc Q&A.
- `docs/02_ARCHITECTURE_SECURITY.md` — No-VPN HTTPS architecture (DuckDNS + Caddy), write-only ingest API, invisible prompt-injection defenses, Oracle 1 GB RAM deployment & server cleanup protocol.
- `docs/03_DATABASE_SCHEMA.md` — SQLite (WAL mode) schema, tables, indexes, seed data, and migration strategy.
- `docs/04_INTEGRATIONS_SPEC.md` — Exact payload formats and API specs for Overland, ActivityWatch sync (Windows 10/11 + Chrome), Garmin Connect Personal API, Gemini 4 Hydrogen tools, Telegram Bot, and Google Drive export.
- `docs/05_IMPLEMENTATION_PLAN.md` — Phased build, test, and deployment checklist.
- `docs/GPS_TUNING_LOG.md` — Append-only GPS & Overland clustering debugging journal and regression index.

---

## 2. Baseline Tech Stack & Hardware Constraints

### Target Server (Initial Deployment)

- **Host:** Existing Oracle Cloud EU VM — AMD E2.1.Micro (**1 vCPU, 1 GB RAM**).
- **Pre-Deploy Audit:** This server currently acts as a sandbox with existing Docker containers. Before stopping, pruning, or modifying anything on the server, inspect what is running (`docker ps -a`, `ss -tulpn`, `free -h`, `df -h`), report findings to the user, and obtain confirmation before cleanup.
- **Swap Requirement:** Ensure at least a **2 GB swap file** is active on the host before Docker builds.
- **Container Budget:** Keep the baseline stack to **2 lightweight Docker Compose containers**:
  1. `caddy` (reverse proxy + automatic Let's Encrypt HTTPS for DuckDNS, ~20 MB RAM).
  2. `lifetracker-app` (single Python `asyncio` process hosting FastAPI ingest + Telegram Bot Long Polling + APScheduler, target < 180 MB RAM).
- **Avoid Heavy Daemons (Baseline):** Do not introduce PostgreSQL, Redis, Celery, or multi-service brokers unless explicitly approved in a future sprint.

### Languages, Libraries & Conventions

- **Python:** 3.12+ (`python:3.12-slim` in Docker), pinned dependencies (`pyproject.toml`).
- **Ingest API:** `fastapi` + `uvicorn` (single worker in production).
- **Database:** `sqlite3` / `aiosqlite` with `PRAGMA journal_mode=WAL; PRAGMA foreign_keys=ON;`.
- **Scheduler:** `apscheduler` running inside the main `asyncio` loop (timezone: `Europe/Bratislava`).
- **Telegram Bot:** `python-telegram-bot` (v21+, **Long Polling** only — no webhook port needed).
- **AI SDK:** Official **`google-genai`** Python SDK (never use deprecated `google-generativeai`).
- **Garmin:** Official **Garmin Connect Personal API** (`https://personal.connectapi.garmin.com`).
- **Windows Clients:** Lightweight standalone Python sync client (`clients/windows_aw_sync/`) for **Windows 10 & Windows 11** (using Chrome `aw-watcher-web` alongside window + AFK watchers), scheduled via Windows Task Scheduler (no Docker required on Windows).
- **Language Split:** All code, database identifiers, comments, logs, and documentation are in **English**. All user-facing Telegram conversations and AI companion responses are in **Slovak**.

---

## 3. Gemini 4 Hydrogen API Conventions

- **Model ID:** `gemini-4-hydrogen`
- **Default Thinking Level:** `thinking_level="MEDIUM"` (optimal balance for evening synthesis, fuzzy time splitting, tool calls, and burnout trend reasoning). Use `thinking_level="HIGH"` only for optional weekly deep-dive & adaptive categorization reports.
- **API Constraints (Important — prevents HTTP 400 errors):**
  - **Do NOT** set `thinking_budget`.
  - **Do NOT** set `thinking_level="MINIMAL"`.
  - **Do NOT** set custom `temperature`, `top_p`, or `top_k` (ignored by the model).
- **Voice Messages:** Pass Telegram OGG/OPUS voice notes directly to `gemini-4-hydrogen` multimodally via `google-genai` (no external Whisper/STT service needed).
- **Structured Actions:** All database queries and writes invoked by the AI must go through strictly typed `pydantic`-validated Function Calling tools.
- **Tool Loop Role Requirement:** When returning `Part.from_function_response(...)` back to Gemini Developer API via `google-genai`, wrap it in `Content(role="user", ...)` (not `role="tool"`, which raises HTTP 400) and append `response.candidates[0].content` verbatim so thought signatures are preserved.

---

## 4. Security & Safety Guardrails (Zero Friction for the User)

All security measures must operate transparently in the background without limiting usability or requiring VPN switching:

1. **Write-Only Public Ingest API:**
   - The public HTTPS server exposes **only `POST` ingest endpoints** (`/ingest/gps`, `/ingest/pc`) plus a minimal `/health` returning `{"status": "ok"}`.
   - **No `GET` endpoints** exposing personal location, PC logs, Garmin data, or work history over HTTP.
   - Each client device (`iphone`, `pc-home`, `laptop-field`) uses its own independent 256-bit Bearer token verified with `hmac.compare_digest`.
2. **Telegram Access Control:**
   - Every Telegram handler checks `update.effective_user.id == settings.ALLOWED_TELEGRAM_USER_ID` first and silently drops all unauthorized updates.
3. **Invisible Prompt-Injection Defense:**
   - Untrusted sensor strings (PC window titles, URLs, OpenStreetMap place names, Garmin text fields) must be stripped of control characters, truncated (max 120 chars per item), and wrapped inside explicit `<untrusted_telemetry_data>...</untrusted_telemetry_data>` XML tags before entering any LLM prompt.
   - **No arbitrary SQL or shell tools:** The AI may only invoke predefined, parameterized Python tools (read-only analytics + structured draft proposals). It has zero shell, filesystem, or outbound HTTP tools.
   - **Natural Confirmation Flow:** Evening work entries proposed by the AI are stored as `draft` and finalized to `confirmed` upon user approval in Telegram (keeping the conversation completely natural). Similarly, weekly adaptive `work_categories` are created/assigned only after user approval.
4. **Secrets & SSH Hygiene:**
   - Never commit `.env`, `.local/`, API tokens, Google OAuth credentials, or SSH private keys to Git. Maintain `.env.example` with placeholders only.
   - For server operations, reference the user's existing local SSH private key path outside the repository (via gitignored `.local/server.md` or `~/.ssh/config`) — never copy `.key` / `.pem` private keys into the project folder.
   - Never log Bearer tokens, API keys, or raw private health/location payloads to stdout.

---

## 5. Development Workflow

- Follow the phased checklist in `docs/05_IMPLEMENTATION_PLAN.md`.
- Write `pytest` tests for each phase (especially ingest idempotency, auth rejection, stay-point clustering, prompt sanitization, and tool validation) and run them before advancing.
- Ensure all ingest endpoints are **idempotent** so offline retries from the field laptop or iPhone never create duplicate rows.
