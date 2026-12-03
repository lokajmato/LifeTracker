# 01 — Product Specification (LifeTracker)

## 1. Vision & User Persona

**User:** Freelance industrial automation engineer based in Slovakia (`Europe/Bratislava`).

**Work Profile:** Highly variable schedule combining:

- **Onsite factory work** (e.g., projects in Dolný Kubín and other cities): hardware wiring, PLC I/O modules, robotics commissioning, SCADA/HMI bring-up, troubleshooting, waiting on mechanical teams.
- **Travel:** Driving to and from client factories.
- **Remote PC work:** Engineering, programming (TIA Portal, EPLAN, SCADA tools, IDEs, documentation), emails, and planning across two Windows computers (with Google Chrome as the primary browser):
  - `pc-home` (Windows 11 desktop at home)
  - `laptop-field` (Windows 10 laptop taken onsite to clients)
- **Personal engineering projects:** Building personal tools and software (such as developing LifeTracker itself).

### Core Problems to Solve

1. **Manual Time Tracking Friction:** Manually starting/stopping timers or writing down hours across projects consistently fails in practice.
2. **Project & Activity Visibility:** Need retrospective visibility into how much time was spent on a specific project—both client work and personal projects—and how that time breaks down across activities discovered organically over time.
3. **Overwork → Burnout → Procrastination Cycle:** High engagement with technical work often leads to multi-day overwork streaks, followed by exhaustion/burnout and prolonged low-energy procrastination where restarting feels hard.
4. **Objective Mirror (Not a Harsh Boss):** The system should act as a calm, objective analytical partner—correlating actual work hours and behavior with Garmin physiological recovery data (Body Battery, Stress, HRV, Sleep) to give honest visibility and early warnings.

---

## 2. Core User Flows

### Flow A: Passive Background Collection (Zero Daily Effort)

Throughout the day, without user intervention or VPN switching:

1. **iPhone (Overland)** records location changes/visits (even offline in factory halls) and uploads batches automatically.
2. **Stay-Point & Travel Detection (Server):** The backend automatically groups GPS points into:
   - **Stay-points** (stationary periods, e.g., >= 15 min within ~150 m radius), matched against `known_places` or reverse-geocoded via OpenStreetMap Nominatim when new.
   - **Trips / Travel segments** between stay-points (automatic duration calculation, e.g., drive to/from Dolný Kubín).
3. **Desktop (`pc-home`) & Laptop (`laptop-field`)** run ActivityWatch locally (window, AFK, and Chrome `aw-watcher-web`) and periodically sync aggregated active window + AFK + browser intervals tagged by `device_id`. Offline periods onsite are queued and uploaded upon reconnection.
4. **Garmin Connect Personal API** is polled automatically (evening before review + morning wake-up/catch-up for overnight sleep & HRV) and stored in full raw JSON depth plus extracted key daily metrics.

---

### Flow B: Daily Evening Review at 20:30 + Morning Garmin Wake-Up Catch-Up

Every day at **20:30 (`Europe/Bratislava`)** (configurable), LifeTracker initiates a short, natural conversation in **Slovak** via Telegram.

#### Missed Review Handling (Morning Garmin Wake-Up Catch-Up)

- If the user does not reply at 20:30 (e.g., still onsite, driving, or already asleep), the bot **does not nag** during the evening or night.
- The next morning, if yesterday's `daily_reviews.status` is still unconfirmed (`pending` or `awaiting_reply`) and `morning_followup_sent_at IS NULL`, a lightweight scheduler polls Garmin's `sleep` endpoint every **15 minutes between 06:00 and 11:00**.
- As soon as Garmin reports today's completed sleep (`sleepEndTimestamp`) plus a **15–20 minute buffer** after wake-up, the bot sends **one** friendly morning message to close out yesterday's entries.
- **Fallback:** If the watch was not worn overnight or has not synced by **09:30**, the bot sends that single morning catch-up message at 09:30. It never nags twice for the same day.

#### What the System Prepares Behind the Scenes (Automatic — User Never Supplies Trends)

Before messaging the user, the backend compiles:

1. **Today's Timeline:**
   - Trips & stay-points (matched to known places/projects, ignoring saved `personal` free-time places, or showing street/city if new).
   - Summarized PC sessions separated by `pc-home` vs `laptop-field` (top apps/Chrome titles/projects, active vs AFK time).
   - Today's Garmin metrics (morning Body Battery, current/min Body Battery, average & peak Stress, Sleep duration/score, HRV, Steps, Activities).
2. **Rolling 7-Day & 14-Day Trend Context (Auto-Computed):**
   - Daily & rolling total work hours, onsite vs. remote split, travel hours.
   - Late-night PC usage frequency (e.g., activity after 21:00).
   - Multi-day Garmin trends (Body Battery morning baseline trajectory, Stress trend, Sleep debt, HRV trend).

#### How the Conversation Works

1. **Concise Summary + Targeted Questions:** The AI sends a clean, easy-to-scan summary of today's detected blocks and asks **only the minimum clarifying questions** needed (typically 1–4 questions):
   - Unrecognized new location? Ask once what client/project/place it is → save to `known_places` for automatic future recognition (if it is a free-time/personal place like a swimming pool, save with `place_type='personal'` and ignore it in future work tracking).
   - Large onsite block (e.g., 10 hours in Dolný Kubín)? Ask casually what the user mainly worked on.
   - Ambiguous PC block? Briefly clarify which project it belongs to (ignoring casual browsing/procrastination).
2. **Natural Text or Voice Reply:** The user replies in Slovak via text or a **Telegram voice message** (handled natively by `gemini-4-hydrogen`).
3. **Fuzzy Time Allocation (Key Requirement):**
   - The user does **not** need to calculate exact hours/minutes or pick rigid category codes during the week.
   - *Example:* Server detects 10h onsite in Dolný Kubín (+ 1h 20m travel). User replies by voice: *"Cesta sedí. V Kubíne som väčšinu času zapájal robota a časť času som zapájal vstupno-výstupné karty na PLCčku."*
   - The AI splits the measured 10h block sensibly (e.g., `6.5h` *"zapájanie robota"* + `3.5h` *"zapájanie I/O kariet PLC"*, marked `estimation_method="fuzzy_split"`, `category_id=NULL`), adds `1.3h` travel under project *Dolný Kubín* (`client_work`), and replies with a brief 2–3 line confirmation summary.
   - Once the user confirms (e.g., *"OK"*, *"super"*, or adjusts *"skôr 50/50"*), entries move from `draft` to `confirmed`.
4. **Constructive Pace & Energy Insight:**
   - When the automatic 7–14 day trend shows signs of overwork or recovery drop (e.g., 4 consecutive 10h+ days with dropping morning Body Battery and rising stress), the AI includes a brief, non-judgmental observation and practical suggestion—helping break the burnout → procrastination loop before a crash occurs.

---

### Flow C: Ad-Hoc Analytical Q&A (Anytime via Telegram)

At any time of day, the user can message or send a voice note to the Telegram bot to query historical data or log a quick note. Examples:

- *"Koľko hodín som už celkovo strávil na projekte Dolný Kubín a ako sa to delí medzi činnosti?"*
- *"Koľko hodín som tento mesiac venoval osobným projektom vs. zákazníkom?"*
- *"Ako vyzerá môj pomer práce a stresu na Garmine za posledné dva týždne?"*
- *"Poznač si, že dnešný výjazd do Žiliny patrí pod projekt Linka 3."*

The AI executes predefined, parameterized read-only analytics tools against SQLite and responds with exact numbers and concise insights in Slovak.

---

### Flow D: Weekly Reflection & Adaptive Categorization (Sunday 19:00)

Once a week (Sunday at 19:00, using `thinking_level="HIGH"`), the bot sends a concise weekly digest in Slovak:

- Total hours by domain (*Pracovné projekty* vs. *Osobné projekty*) and by project.
- Work-load vs. Garmin recovery correlation across the week.
- **Adaptive Activity Categorization:** The AI inspects the week's uncategorized `work_entries` (together with any already-existing `work_categories`), groups recurring activities organically (e.g., *"Zapájanie & Robotika"*, *"PLC programovanie"*, *"Cestovanie"*, *"Vývoj aplikácií"*), and **proposes** new/existing category assignments in Telegram. Only after the user confirms or adjusts the proposal does the AI call `apply_weekly_categorization` to create categories and tag the entries.
- One or two concrete observations to optimize the upcoming week.

---

### Flow E: Nightly Google Drive Export & Backup

After evening confirmation (nightly job at 02:30):

1. Export/append newly confirmed `work_entries` (tracked per entry via `exported_to_gdrive_at`, so morning catch-ups or late edits also sync cleanly without duplicates) to a structured **Google Sheet** (`LifeTracker_Log`) on Google Drive.
2. Export a human-readable daily **Markdown + JSON** snapshot (timeline + confirmed entries + Garmin summary) into a dated folder on Google Drive.
3. Upload a safe backup copy of the SQLite database file.

---

## 3. Domain Taxonomy (Extensible 2-Domain Model + Adaptive Categories)

### Layer 1: Top-Level Project Domains (`domains` table — Initial Seed)

Instead of forcing rigid administrative/personal buckets upfront, V1 starts with **two clean, extensible domains** stored in SQLite (`domains` table) so additional domains (e.g., *Administratíva*, *Šport / Zdravie*) can be added later without breaking historical data:

| Code | Slovak Display Name | Purpose |
| :--- | :--- | :--- |
| `client_work` | Pracovné projekty | Paid client projects, commissioning, programming, onsite travel, client engineering |
| `personal_projects` | Osobné projekty | Personal technical projects & self-development (e.g., developing LifeTracker) |

### Projects

Projects are dynamic and created automatically or on user confirmation, each linked to a `domain_id` (e.g., `Fontána – Kaliaca pec` → `client_work`, `LifeTracker` → `personal_projects`).

- **Recommended Naming & Rich Context:** Keep project `name` short and unambiguous (`Client – Short subject`, e.g., `Fontána – Kaliaca pec`), group concurrent projects at the same customer under a shared `client_name` (e.g., `Fontána`), store detailed engineering context in `projects.notes` (fed into Gemini's prompt context so the user never has to repeat project codes), and optionally attach PC window-title hints in `keywords_json`.
- **Physical Site vs. Project Mapping:** Industrial facilities saved in `known_places` (`place_type = 'client_site'`, recommended `radius_m = 300–400 m` for factory halls) represent physical locations rather than single projects. If that client has only one active project, Gemini assumes it automatically from the stay-point; if multiple active projects run concurrently at the same plant, Gemini asks briefly which project(s) the user worked on.

### Layer 2: Adaptive Work Categories (`work_categories` table)

- Starts **empty** (`0` pre-seeded rigid categories).
- During the week, `work_entries.category_id` may be `NULL` while `work_entries.notes` captures the natural description of what was done.
- Every Sunday at 19:00, Gemini clusters the week's activities and proposes clean categories for user approval, building a personalized, non-bloated taxonomy directly from real work.

### Free Time & Procrastination Handling

- **Free time / private places** (e.g., swimming pool, shopping, family visits): When first encountered, the user identifies the place once and it is saved to `known_places` with `place_type = 'personal'`. Future visits are automatically ignored in work tracking and never create `work_entries`.
- **PC browsing / unplanned distraction:** Casual browsing or procrastination on Chrome is **not** recorded in `work_entries` so project hour totals remain strictly accurate. However, raw `raw_pc_events` and Garmin metrics remain stored in SQLite so the 7–14 day trend analyzer can still spot overwork → fatigue → late-night/procrastination patterns.

> **Note on Billing (`is_billable`):** The database schema includes an optional `is_billable` flag for future use, but V1 treats time entries primarily as **activity & retrospective tracking** without forcing billing decisions during evening reviews.

---

## 4. Explicit Non-Goals for V1 (Keep It Lean)

To ensure fast delivery and stay well within the 1 GB RAM server budget, V1 explicitly **excludes**:

- Custom web frontend / React dashboard (Telegram + Google Drive cover 100% of V1 UX).
- Automated PDF invoice generation or accounting integrations.
- Multi-user authentication or public registration.
- Manual map/geofence drawing UI.
