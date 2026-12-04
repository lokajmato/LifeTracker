"""Garmin Connect Personal API sync, raw JSON archiving, and metric extraction."""

import asyncio
import base64
import json
import logging
import time
from datetime import UTC, datetime
from typing import Any

import aiosqlite
import httpx

logger = logging.getLogger(__name__)

GARMIN_BASE_URL = "https://personal.connectapi.garmin.com"
TOKEN_EXCHANGE_PATH = "/personalapitoken-service/personal-api/personal-api-key/token"

GARMIN_ENDPOINTS: dict[str, str] = {
    "daily_summary": "/usersummary-service/v2/dailysummaries?startDate={date}&endDate={date}",
    "body_battery": "/wellness-service/wellness/bodyBattery/reports/daily?startDate={date}&endDate={date}",
    "stress": "/usersummary-service/stats/stress/daily/{date}/{date}",
    "sleep": "/sleep-service/sleep/dailySleep?date={date}",
    "hrv": "/hrv-service/hrv/{date}",
    "heart_rate": "/wellness-service/wellness/dailyHeartRate?date={date}",
    "steps": "/usersummary-service/stats/steps/daily/{date}/{date}",
    "spo2": "/wellness-service/wellness/daily/spo2acclimation/{date}",
    "activities": "/activitylist-service/activities/search/activities?startDate={date}&endDate={date}",
}


def _unwrap_dict(payload: Any) -> dict[str, Any]:
    """Return dict payload, unwrapping {'data': [{...}]} or [{...}] shapes."""
    if isinstance(payload, dict):
        data_list = payload.get("data")
        if isinstance(data_list, list) and data_list and isinstance(data_list[0], dict):
            return data_list[0]
        return payload
    if isinstance(payload, list) and payload and isinstance(payload[0], dict):
        return payload[0]
    return {}


def _to_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return round(float(value))
    except (TypeError, ValueError):
        return None


def _to_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return round(float(value), 2)
    except (TypeError, ValueError):
        return None


def _normalize_timestamp(value: Any) -> str | None:
    """Convert epoch milliseconds/seconds or ISO string to UTC ISO-8601 Z string."""
    if value is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        seconds = value / 1000.0 if value > 1e11 else float(value)
        return datetime.fromtimestamp(seconds, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    if isinstance(value, str) and value.strip():
        raw = value.strip()
        try:
            dt = datetime.fromisoformat(raw)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            else:
                dt = dt.astimezone(UTC)
            return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        except ValueError:
            return raw
    return None


def _extract_sleep_metrics(sleep_payload: Any) -> dict[str, Any]:
    """Extract sleep duration, score, stages, and wake-up timestamp."""
    root = _unwrap_dict(sleep_payload)
    dto = root.get("dailySleepDTO") if isinstance(root.get("dailySleepDTO"), dict) else root
    if not isinstance(dto, dict):
        return {}

    sleep_sec = dto.get("sleepTimeSeconds")
    deep_sec = dto.get("deepSleepSeconds")
    rem_sec = dto.get("remSleepSeconds")

    scores = dto.get("sleepScores")
    score_val: Any = dto.get("sleepScore")
    if score_val is None and isinstance(scores, dict):
        overall = scores.get("overall")
        score_val = overall.get("value") if isinstance(overall, dict) else overall

    end_ts = (
        dto.get("sleepEndTimestampGMT")
        or dto.get("sleepEndTimestampLocal")
        or root.get("sleepEndTimestampGMT")
        or root.get("sleepEndTimestampLocal")
    )

    return {
        "sleep_duration_min": _to_int(sleep_sec / 60.0) if sleep_sec is not None else None,
        "sleep_score": _to_int(score_val),
        "deep_sleep_min": _to_int(deep_sec / 60.0) if deep_sec is not None else None,
        "rem_sleep_min": _to_int(rem_sec / 60.0) if rem_sec is not None else None,
        "sleep_end_at": _normalize_timestamp(end_ts),
    }


def _extract_body_battery_metrics(bb_payload: Any, summary: dict[str, Any]) -> dict[str, Any]:
    """Extract Body Battery morning max, min, charged, and drained values."""
    bb = _unwrap_dict(bb_payload)

    charged = _to_int(bb.get("charged") or summary.get("bodyBatteryChargedValue"))
    drained = _to_int(bb.get("drained") or summary.get("bodyBatteryDrainedValue"))
    bb_max = _to_int(
        bb.get("highestValue")
        or bb.get("bodyBatteryHighestValue")
        or summary.get("bodyBatteryHighestValue")
    )
    bb_min = _to_int(
        bb.get("lowestValue")
        or bb.get("bodyBatteryLowestValue")
        or summary.get("bodyBatteryLowestValue")
    )

    values_array = bb.get("bodyBatteryValuesArray")
    if isinstance(values_array, list):
        levels: list[int] = []
        for entry in values_array:
            if isinstance(entry, (list, tuple)) and len(entry) >= 2 and entry[1] is not None:
                lvl = _to_int(entry[1])
                if lvl is not None:
                    levels.append(lvl)
            elif isinstance(entry, dict) and entry.get("value") is not None:
                lvl = _to_int(entry.get("value"))
                if lvl is not None:
                    levels.append(lvl)
        if levels:
            if bb_max is None:
                bb_max = max(levels)
            if bb_min is None:
                bb_min = min(levels)

    return {
        "body_battery_morning_max": bb_max,
        "body_battery_min": bb_min,
        "body_battery_charged": charged,
        "body_battery_drained": drained,
    }


def extract_daily_metrics(calendar_date: str, payloads: dict[str, Any]) -> dict[str, Any]:
    """Extract headline daily Garmin metrics from raw endpoint JSON payloads."""
    summary = _unwrap_dict(payloads.get("daily_summary"))
    stress = _unwrap_dict(payloads.get("stress"))
    hrv_root = _unwrap_dict(payloads.get("hrv"))
    hrv_summary = (
        hrv_root.get("hrvSummary") if isinstance(hrv_root.get("hrvSummary"), dict) else hrv_root
    )
    hr = _unwrap_dict(payloads.get("heart_rate"))
    steps_raw = payloads.get("steps")
    activities_raw = payloads.get("activities")

    sleep_metrics = _extract_sleep_metrics(payloads.get("sleep"))
    bb_metrics = _extract_body_battery_metrics(payloads.get("body_battery"), summary)

    stress_vals = stress["values"] if isinstance(stress.get("values"), dict) else stress
    stress_avg = _to_int(
        stress_vals.get("overallStressLevel")
        or stress_vals.get("averageStressLevel")
        or summary.get("averageStressLevel")
    )
    stress_max = _to_int(
        stress_vals.get("maxStressLevel") or summary.get("maxStressLevel")
    )
    high_stress_sec = stress_vals.get("highStressDuration") or summary.get("highStressDuration")
    stress_high_min = (
        _to_int(high_stress_sec / 60.0)
        if high_stress_sec is not None
        else _to_int(stress_vals.get("highStressMinutes"))
    )

    hrv_avg = _to_float(
        hrv_summary.get("lastNightAvg") or hrv_summary.get("weeklyAvg")
    )
    hrv_status = hrv_summary.get("status") if isinstance(hrv_summary.get("status"), str) else None

    resting_hr = _to_int(
        hr.get("restingHeartRate") or summary.get("restingHeartRate")
    )

    steps_val = None
    if isinstance(steps_raw, list) and steps_raw:
        total_steps = sum(
            _to_int(
                item.get("totalSteps") if item.get("totalSteps") is not None else item.get("steps")
            )
            or 0
            for item in steps_raw
            if isinstance(item, dict)
        )
        steps_val = total_steps if total_steps > 0 else _to_int(summary.get("totalSteps"))
    elif isinstance(steps_raw, dict):
        steps_val = _to_int(steps_raw.get("totalSteps") or steps_raw.get("steps"))
    if steps_val is None:
        steps_val = _to_int(summary.get("totalSteps"))

    moderate_min = _to_int(summary.get("moderateIntensityMinutes")) or 0
    vigorous_min = _to_int(summary.get("vigorousIntensityMinutes")) or 0
    active_minutes = (
        moderate_min + vigorous_min
        if (
            summary.get("moderateIntensityMinutes") is not None
            or summary.get("vigorousIntensityMinutes") is not None
        )
        else _to_int(summary.get("activeSeconds") / 60.0)
        if summary.get("activeSeconds") is not None
        else None
    )

    activities_list: list[dict[str, Any]] = []
    if isinstance(activities_raw, list):
        activities_list = [a for a in activities_raw if isinstance(a, dict)]
    elif isinstance(activities_raw, dict) and isinstance(activities_raw.get("activityList"), list):
        activities_list = [
            a for a in activities_raw["activityList"] if isinstance(a, dict)
        ]

    activities_count = len(activities_list) if activities_raw is not None else None
    activities_summary: str | None = None
    if activities_list:
        parts: list[str] = []
        for act in activities_list[:5]:
            name = act.get("activityName") or (
                act.get("activityType", {}).get("typeKey")
                if isinstance(act.get("activityType"), dict)
                else "activity"
            )
            dur_min = _to_int((act.get("duration") or 0) / 60.0)
            parts.append(f"{name} ({dur_min} min)" if dur_min else str(name))
        activities_summary = ", ".join(parts)

    return {
        "calendar_date": calendar_date,
        **sleep_metrics,
        **bb_metrics,
        "stress_avg": stress_avg,
        "stress_max": stress_max,
        "stress_high_min": stress_high_min,
        "hrv_last_night_avg": hrv_avg,
        "hrv_status": hrv_status,
        "resting_hr": resting_hr,
        "steps": steps_val,
        "active_minutes": active_minutes,
        "activities_count": activities_count,
        "activities_summary": activities_summary,
    }


class GarminSyncClient:
    """Async client for syncing Garmin Connect Personal API into SQLite."""

    def __init__(
        self,
        api_key: str,
        http_client: httpx.AsyncClient | None = None,
        base_url: str = GARMIN_BASE_URL,
    ) -> None:
        self._api_key = api_key.strip()
        self._http_client = http_client
        self._base_url = base_url.rstrip("/")
        self._bearer_token: str | None = None
        self._token_expires_at: float = 0.0

    async def exchange_token(self, client: httpx.AsyncClient, force_refresh: bool = False) -> str:
        """Exchange Garmin Personal API Key for a short-lived Bearer token."""
        if (
            not force_refresh
            and self._bearer_token is not None
            and time.monotonic() < self._token_expires_at
        ):
            return self._bearer_token

        if not self._api_key:
            raise ValueError("GARMIN_PERSONAL_API_KEY is not configured")

        response = await client.post(
            f"{self._base_url}{TOKEN_EXCHANGE_PATH}",
            headers={"Authorization": f"ApiKey {self._api_key}"},
            timeout=15.0,
        )
        if response.status_code in (502, 503, 504):
            await asyncio.sleep(2.0)
            response = await client.post(
                f"{self._base_url}{TOKEN_EXCHANGE_PATH}",
                headers={"Authorization": f"ApiKey {self._api_key}"},
                timeout=15.0,
            )
        response.raise_for_status()

        raw_text = response.text.strip().strip('"')
        expires_in = 3300.0
        token: str | None = None

        if raw_text.startswith("{"):
            data = response.json()
            token = data.get("access_token") or data.get("token")
            if data.get("expires_in"):
                expires_in = float(data["expires_in"])
        elif raw_text:
            token = raw_text
            parts = token.split(".")
            if len(parts) == 3:
                try:
                    padded = parts[1] + "=" * (-len(parts[1]) % 4)
                    claims = json.loads(base64.urlsafe_b64decode(padded))
                    if isinstance(claims.get("exp"), (int, float)):
                        expires_in = max(60.0, float(claims["exp"]) - time.time())
                except (ValueError, TypeError):
                    pass

        if not token:
            raise ValueError("Garmin token exchange response missing access_token")

        self._bearer_token = str(token)
        self._token_expires_at = time.monotonic() + max(60.0, expires_in - 60.0)
        return self._bearer_token

    async def _fetch_endpoint(
        self,
        client: httpx.AsyncClient,
        endpoint_name: str,
        path_template: str,
        calendar_date: str,
    ) -> Any | None:
        token = await self.exchange_token(client)
        url = f"{self._base_url}{path_template.format(date=calendar_date)}"
        response = await client.get(
            url,
            headers={"Authorization": f"Bearer {token}"},
            timeout=20.0,
        )
        if response.status_code == 401:
            token = await self.exchange_token(client, force_refresh=True)
            response = await client.get(
                url,
                headers={"Authorization": f"Bearer {token}"},
                timeout=20.0,
            )

        if response.status_code in (204, 404):
            logger.warning("Garmin endpoint %s returned %s for %s", endpoint_name, response.status_code, calendar_date)
            return None

        response.raise_for_status()
        if not response.content:
            return None
        return response.json()

    async def sync_date(
        self,
        conn: aiosqlite.Connection,
        calendar_date: str,
        endpoints: tuple[str, ...] | None = None,
    ) -> dict[str, Any]:
        """Fetch selected Garmin endpoints for calendar_date and persist raw + metrics."""
        target_endpoints = endpoints or tuple(GARMIN_ENDPOINTS.keys())
        owns_client = self._http_client is None
        client = self._http_client or httpx.AsyncClient()

        payloads: dict[str, Any] = {}
        synced_endpoints: list[str] = []
        failed_endpoints: list[str] = []

        try:
            now_utc = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
            for name in target_endpoints:
                path_template = GARMIN_ENDPOINTS.get(name)
                if path_template is None:
                    continue
                try:
                    data = await self._fetch_endpoint(client, name, path_template, calendar_date)
                except (httpx.HTTPError, ValueError) as exc:
                    logger.warning("Garmin sync failed for %s (%s): %s", name, calendar_date, exc)
                    failed_endpoints.append(name)
                    continue

                if data is None:
                    continue

                payloads[name] = data
                synced_endpoints.append(name)
                await conn.execute(
                    """
                    INSERT INTO garmin_raw_daily (
                        calendar_date, endpoint_type, payload_json, fetched_at
                    ) VALUES (?, ?, ?, ?)
                    ON CONFLICT(calendar_date, endpoint_type) DO UPDATE SET
                        payload_json = excluded.payload_json,
                        fetched_at = excluded.fetched_at
                    """,
                    (calendar_date, name, json.dumps(data), now_utc),
                )

            metrics = extract_daily_metrics(calendar_date, payloads)
            if payloads:
                await conn.execute(
                    """
                    INSERT INTO garmin_metrics_daily (
                        calendar_date, sleep_duration_min, sleep_score, deep_sleep_min,
                        rem_sleep_min, sleep_end_at, body_battery_morning_max,
                        body_battery_min, body_battery_charged, body_battery_drained,
                        stress_avg, stress_max, stress_high_min, hrv_last_night_avg,
                        hrv_status, resting_hr, steps, active_minutes,
                        activities_count, activities_summary, updated_at
                    ) VALUES (
                        :calendar_date, :sleep_duration_min, :sleep_score, :deep_sleep_min,
                        :rem_sleep_min, :sleep_end_at, :body_battery_morning_max,
                        :body_battery_min, :body_battery_charged, :body_battery_drained,
                        :stress_avg, :stress_max, :stress_high_min, :hrv_last_night_avg,
                        :hrv_status, :resting_hr, :steps, :active_minutes,
                        COALESCE(:activities_count, 0), :activities_summary, :updated_at
                    )
                    ON CONFLICT(calendar_date) DO UPDATE SET
                        sleep_duration_min = COALESCE(excluded.sleep_duration_min, garmin_metrics_daily.sleep_duration_min),
                        sleep_score = COALESCE(excluded.sleep_score, garmin_metrics_daily.sleep_score),
                        deep_sleep_min = COALESCE(excluded.deep_sleep_min, garmin_metrics_daily.deep_sleep_min),
                        rem_sleep_min = COALESCE(excluded.rem_sleep_min, garmin_metrics_daily.rem_sleep_min),
                        sleep_end_at = COALESCE(excluded.sleep_end_at, garmin_metrics_daily.sleep_end_at),
                        body_battery_morning_max = COALESCE(excluded.body_battery_morning_max, garmin_metrics_daily.body_battery_morning_max),
                        body_battery_min = COALESCE(excluded.body_battery_min, garmin_metrics_daily.body_battery_min),
                        body_battery_charged = COALESCE(excluded.body_battery_charged, garmin_metrics_daily.body_battery_charged),
                        body_battery_drained = COALESCE(excluded.body_battery_drained, garmin_metrics_daily.body_battery_drained),
                        stress_avg = COALESCE(excluded.stress_avg, garmin_metrics_daily.stress_avg),
                        stress_max = COALESCE(excluded.stress_max, garmin_metrics_daily.stress_max),
                        stress_high_min = COALESCE(excluded.stress_high_min, garmin_metrics_daily.stress_high_min),
                        hrv_last_night_avg = COALESCE(excluded.hrv_last_night_avg, garmin_metrics_daily.hrv_last_night_avg),
                        hrv_status = COALESCE(excluded.hrv_status, garmin_metrics_daily.hrv_status),
                        resting_hr = COALESCE(excluded.resting_hr, garmin_metrics_daily.resting_hr),
                        steps = COALESCE(excluded.steps, garmin_metrics_daily.steps),
                        active_minutes = COALESCE(excluded.active_minutes, garmin_metrics_daily.active_minutes),
                        activities_count = COALESCE(:activities_count, garmin_metrics_daily.activities_count),
                        activities_summary = COALESCE(excluded.activities_summary, garmin_metrics_daily.activities_summary),
                        updated_at = excluded.updated_at
                    """,
                    {**metrics, "updated_at": now_utc},
                )
            await conn.commit()
        finally:
            if owns_client:
                await client.aclose()

        return {
            "calendar_date": calendar_date,
            "synced_endpoints": synced_endpoints,
            "failed_endpoints": failed_endpoints,
            "metrics": metrics,
        }

    async def sync_sleep_only(
        self,
        conn: aiosqlite.Connection,
        calendar_date: str,
    ) -> str | None:
        """Fetch only the sleep endpoint for morning wake-up detection."""
        result = await self.sync_date(conn, calendar_date, endpoints=("sleep",))
        return result["metrics"].get("sleep_end_at")
