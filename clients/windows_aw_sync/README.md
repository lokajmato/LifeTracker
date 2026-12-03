# LifeTracker Windows ActivityWatch Sync Client

Lightweight, zero-dependency Python sync script for **Windows 11 (`pc-home`)** and **Windows 10 (`laptop-field`)**.

## 1. Prerequisites

1. **ActivityWatch** installed and running locally (`http://localhost:5600`).
2. **Google Chrome extension `aw-watcher-web`** installed for browser tab/URL tracking:
   - Chrome Web Store: https://chromewebstore.google.com/detail/activitywatch-web-watcher/nglaklhklhcoonedhgnpgddginnjdadi
3. **Python 3.10+** installed on Windows.

## 2. Dry-Run Verification (Local ActivityWatch Only)

```powershell
py clients\windows_aw_sync\aw_sync.py --dry-run
```

You should see discovered `aw-watcher-window_*`, `aw-watcher-afk_*`, and (once the Chrome extension is installed) `aw-watcher-web-chrome*` buckets.

## 3. One-Command Scheduled Task Setup

Run in PowerShell with your device-specific endpoint and Bearer token:

```powershell
.\clients\windows_aw_sync\install_task.ps1 `
  -EndpointUrl "https://<subdomain>.duckdns.org/ingest/pc" `
  -Token "<INGEST_TOKEN_PC_HOME_OR_LAPTOP_FIELD>"
```

This writes `%LOCALAPPDATA%\LifeTracker\config.json` and registers a Windows Task Scheduler job (`LifeTracker-AW-Sync`) running every **15 minutes** and at user logon.

## 4. Offline Resilience

When the field laptop has no internet connection inside a factory hall, `aw_sync.py` leaves `%LOCALAPPDATA%\LifeTracker\sync_state.json` untouched and exits cleanly. Once Wi-Fi or a mobile hotspot reconnects, the next run automatically uploads the queued backlog; server-side deduplication handles overlapping windows idempotently.
