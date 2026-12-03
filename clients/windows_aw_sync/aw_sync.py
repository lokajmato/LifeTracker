"""Standalone, offline-resilient ActivityWatch sync client for Windows 10 & 11.

Uses only the Python standard library so no third-party packages are required.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("lifetracker.aw_sync")

DEFAULT_AW_BASE_URL = "http://localhost:5600"
MIN_EVENT_DURATION_SEC = 2.0
MAX_MERGE_GAP_SEC = 2.0
OVERLAP_LOOKBACK_MINUTES = 5
INITIAL_LOOKBACK_HOURS = 24
MAX_BATCH_SIZE = 1000


def get_default_data_dir() -> Path:
    """Return %LOCALAPPDATA%\\LifeTracker on Windows or ~/.local/share/LifeTracker."""
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        return Path(local_app_data) / "LifeTracker"
    return Path.home() / ".local" / "share" / "LifeTracker"


def _parse_iso_utc(value: str) -> datetime:
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _format_iso_utc(dt: datetime) -> str:
    dt_utc = dt.astimezone(UTC)
    if dt_utc.microsecond:
        return dt_utc.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    return dt_utc.strftime("%Y-%m-%dT%H:%M:%SZ")


def classify_bucket_type(bucket_id: str) -> str | None:
    """Map an ActivityWatch bucket ID to LifeTracker bucket_type, or None if ignored."""
    if bucket_id.startswith("aw-watcher-window_"):
        return "window"
    if bucket_id.startswith("aw-watcher-afk_"):
        return "afk"
    if bucket_id.startswith("aw-watcher-web-"):
        return "web"
    return None


def normalize_and_merge_events(
    bucket_type: str,
    raw_events: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Filter ultra-short noise (< 2s), normalize fields, and merge adjacent duplicates."""
    normalized: list[dict[str, Any]] = []

    for event in sorted(raw_events, key=lambda e: str(e.get("timestamp", ""))):
        duration = float(event.get("duration") or 0.0)
        if duration < MIN_EVENT_DURATION_SEC:
            continue

        ts_raw = event.get("timestamp")
        if not ts_raw:
            continue
        start_dt = _parse_iso_utc(str(ts_raw))
        data = event.get("data") or {}

        if bucket_type == "afk":
            status_val = str(data.get("status", "")).lower()
            is_afk = status_val == "afk"
            app_name = None
            window_title = None
            url = None
        elif bucket_type == "web":
            is_afk = False
            app_name = "chrome"
            window_title = data.get("title")
            url = data.get("url")
        else:  # window
            is_afk = False
            app_name = data.get("app")
            window_title = data.get("title")
            url = None

        item = {
            "bucket_type": bucket_type,
            "started_at": _format_iso_utc(start_dt),
            "duration_seconds": round(duration, 2),
            "app_name": app_name,
            "window_title": window_title,
            "url": url,
            "is_afk": is_afk,
            "_start_dt": start_dt,
        }

        if normalized:
            prev = normalized[-1]
            prev_end = prev["_start_dt"] + timedelta(seconds=prev["duration_seconds"])
            gap_sec = (start_dt - prev_end).total_seconds()
            same_identity = (
                prev["bucket_type"] == item["bucket_type"]
                and prev["app_name"] == item["app_name"]
                and prev["window_title"] == item["window_title"]
                and prev["url"] == item["url"]
                and prev["is_afk"] == item["is_afk"]
            )
            if same_identity and -1.0 <= gap_sec <= MAX_MERGE_GAP_SEC:
                new_end = max(prev_end, start_dt + timedelta(seconds=duration))
                prev["duration_seconds"] = round(
                    (new_end - prev["_start_dt"]).total_seconds(), 2
                )
                continue

        normalized.append(item)

    for entry in normalized:
        entry.pop("_start_dt", None)
    return normalized


def _http_get_json(url: str, timeout: float = 10.0) -> Any:
    req = urllib.request.Request(url, method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _http_post_json(
    url: str,
    payload: dict[str, Any],
    token: str,
    timeout: float = 20.0,
) -> dict[str, Any]:
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def load_json_file(path: Path) -> dict[str, Any]:
    """Read JSON object from path if it exists, otherwise return empty dict."""
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def save_json_file(path: Path, data: dict[str, Any]) -> None:
    """Atomically write JSON object to path."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(".tmp")
    tmp_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    tmp_path.replace(path)


def run_sync(
    config_path: Path,
    state_path: Path,
    dry_run: bool = False,
    aw_base_url_override: str | None = None,
) -> int:
    """Run one ActivityWatch sync cycle. Returns 0 even on offline network errors."""
    config = load_json_file(config_path)
    aw_base_url = (
        aw_base_url_override
        or config.get("aw_base_url")
        or DEFAULT_AW_BASE_URL
    ).rstrip("/")
    endpoint_url = str(config.get("endpoint_url") or "").strip()
    token = str(config.get("token") or "").strip()

    if not dry_run and (not endpoint_url or not token):
        logger.error("Missing endpoint_url or token in %s", config_path)
        return 1

    try:
        buckets_raw = _http_get_json(f"{aw_base_url}/api/0/buckets/")
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        logger.info("ActivityWatch not reachable at %s (%s); skipping cycle.", aw_base_url, exc)
        return 0

    state = load_json_file(state_path)
    buckets_state: dict[str, str] = state.setdefault("buckets", {})

    now_utc = datetime.now(UTC)
    now_iso = _format_iso_utc(now_utc)
    state_updated = False

    for bucket_id in sorted(buckets_raw):
        bucket_type = classify_bucket_type(bucket_id)
        if bucket_type is None:
            continue

        last_synced_str = buckets_state.get(bucket_id)
        if last_synced_str:
            start_dt = _parse_iso_utc(last_synced_str) - timedelta(
                minutes=OVERLAP_LOOKBACK_MINUTES
            )
        else:
            start_dt = now_utc - timedelta(hours=INITIAL_LOOKBACK_HOURS)

        query = urllib.parse.urlencode(
            {
                "start": _format_iso_utc(start_dt),
                "end": now_iso,
            }
        )
        events_url = f"{aw_base_url}/api/0/buckets/{urllib.parse.quote(bucket_id, safe='')}/events?{query}"

        try:
            raw_events = _http_get_json(events_url)
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            logger.warning("Failed reading bucket %s: %s", bucket_id, exc)
            continue

        events = normalize_and_merge_events(bucket_type, raw_events)
        if dry_run:
            logger.info(
                "[DRY RUN] Bucket %s (%s): %d raw -> %d normalized events",
                bucket_id,
                bucket_type,
                len(raw_events),
                len(events),
            )
            continue

        if not events:
            buckets_state[bucket_id] = now_iso
            state_updated = True
            continue

        upload_ok = True
        total_inserted = 0
        total_skipped = 0
        for idx in range(0, len(events), MAX_BATCH_SIZE):
            chunk = events[idx : idx + MAX_BATCH_SIZE]
            try:
                res = _http_post_json(endpoint_url, {"events": chunk}, token)
                total_inserted += int(res.get("inserted", 0))
                total_skipped += int(res.get("skipped_duplicates", 0))
            except urllib.error.HTTPError as exc:
                logger.warning(
                    "Ingest server returned HTTP %s for bucket %s; keeping sync cursor unchanged.",
                    exc.code,
                    bucket_id,
                )
                upload_ok = False
                break
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
                logger.info(
                    "Ingest server unreachable (%s); keeping sync cursor for offline retry.",
                    exc,
                )
                upload_ok = False
                break

        if upload_ok:
            buckets_state[bucket_id] = now_iso
            state_updated = True
            logger.info(
                "Synced %s: inserted=%d, skipped_duplicates=%d",
                bucket_id,
                total_inserted,
                total_skipped,
            )

    if state_updated and not dry_run:
        save_json_file(state_path, state)

    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="LifeTracker ActivityWatch sync client")
    default_dir = get_default_data_dir()
    parser.add_argument(
        "--config",
        type=Path,
        default=default_dir / "config.json",
        help="Path to client config.json",
    )
    parser.add_argument(
        "--state",
        type=Path,
        default=default_dir / "sync_state.json",
        help="Path to sync_state.json",
    )
    parser.add_argument(
        "--aw-url",
        default=None,
        help="Override local ActivityWatch base URL (default: http://localhost:5600)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Read local ActivityWatch buckets/events without uploading or updating state",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run a single sync cycle and exit (default behavior)",
    )
    args = parser.parse_args(argv)
    return run_sync(
        config_path=args.config,
        state_path=args.state,
        dry_run=args.dry_run,
        aw_base_url_override=args.aw_url,
    )


if __name__ == "__main__":
    sys.exit(main())
