"""Phase 3 tests for Gemini 4 Hydrogen agent, Telegram bot guard, and APScheduler jobs."""

from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

from google.genai import types

from app.ai.agent import MAX_TOOL_CALLS_PER_TURN, LifeTrackerAgent
from app.bot.telegram_bot import (
    format_system_status,
    format_today_snapshot,
    format_week_summary,
    is_authorized_update,
    split_telegram_message,
)
from app.config import Settings
from app.db.connection import init_db
from app.scheduler.jobs import create_scheduler, run_morning_wakeup_catchup


class _FakeAsyncModels:
    def __init__(self, responses: list[SimpleNamespace]) -> None:
        self._responses = list(responses)
        self.calls: list[dict] = []

    async def generate_content(self, *, model: str, contents: list, config: types.GenerateContentConfig):
        self.calls.append({"model": model, "contents": contents, "config": config})
        return self._responses.pop(0)


class _FakeGenAIClient:
    def __init__(self, responses: list[SimpleNamespace]) -> None:
        self.models = _FakeAsyncModels(responses)
        self.aio = SimpleNamespace(models=self.models)


def _make_fc_response(name: str, args: dict, call_id: str = "fc_1") -> SimpleNamespace:
    fc = SimpleNamespace(name=name, args=args, id=call_id)
    part = types.Part.from_text(text="tool_call_placeholder")
    content = types.Content(role="model", parts=[part])
    return SimpleNamespace(
        function_calls=[fc],
        candidates=[SimpleNamespace(content=content)],
        text=None,
    )


def _make_text_response(text: str) -> SimpleNamespace:
    content = types.Content(role="model", parts=[types.Part.from_text(text=text)])
    return SimpleNamespace(
        function_calls=[],
        candidates=[SimpleNamespace(content=content)],
        text=text,
    )


async def test_agent_tool_loop_thinking_config_and_voice(tmp_path: Path) -> None:
    db = await init_db(str(tmp_path / "agent.db"))
    try:
        settings = Settings(
            database_path=str(tmp_path / "agent.db"),
            gemini_api_key="test-key",
            gemini_model="gemini-4-hydrogen",
        )
        fake_client = _FakeGenAIClient(
            responses=[
                _make_fc_response(
                    "create_project",
                    {"name": "Dolný Kubín", "domain_code": "client_work"},
                ),
                _make_text_response("Vytvoril som projekt Dolný Kubín."),
            ]
        )
        agent = LifeTrackerAgent(db, settings, genai_client=fake_client)

        reply = await agent.handle_user_message(
            audio_bytes=b"OggS-fake-opus-bytes",
            audio_mime_type="audio/ogg",
            local_date="2026-12-03",
        )
        assert "Dolný Kubín" in reply
        assert len(fake_client.models.calls) == 2

        first_call = fake_client.models.calls[0]
        cfg: types.GenerateContentConfig = first_call["config"]
        assert first_call["model"] == "gemini-4-hydrogen"
        assert cfg.thinking_config.thinking_level == "MEDIUM"
        assert cfg.thinking_config.thinking_budget is None
        assert cfg.temperature is None
        assert cfg.top_p is None
        assert cfg.top_k is None
        assert cfg.automatic_function_calling.disable is True

        # Voice bytes were attached multimodally
        user_parts = first_call["contents"][0].parts
        assert any(
            getattr(p, "inline_data", None) is not None
            and p.inline_data.mime_type == "audio/ogg"
            for p in user_parts
        )

        # Second call contains preserved model content + tool response content
        second_contents = fake_client.models.calls[1]["contents"]
        assert len(second_contents) == 3
        assert second_contents[2].role == "user"
        assert second_contents[2].parts[0].function_response.name == "create_project"

        # Weekly digest uses HIGH thinking level
        weekly_client = _FakeGenAIClient(responses=[_make_text_response("Nedeľný prehľad hotový.")])
        weekly_agent = LifeTrackerAgent(db, settings, genai_client=weekly_client)
        w_reply = await weekly_agent.generate_weekly_digest("2026-12-06")
        assert "Nedeľný prehľad" in w_reply
        assert weekly_client.models.calls[0]["config"].thinking_config.thinking_level == "HIGH"
    finally:
        await db.close()


async def test_agent_respects_max_tool_calls_bound(tmp_path: Path) -> None:
    db = await init_db(str(tmp_path / "agent_cap.db"))
    try:
        settings = Settings(database_path=str(tmp_path / "agent_cap.db"), gemini_api_key="test-key")
        loop_responses = [
            _make_fc_response("get_workload_and_garmin_trend", {"days": 7}, call_id=f"fc_{i}")
            for i in range(MAX_TOOL_CALLS_PER_TURN)
        ] + [_make_text_response("Ukončené po limite nástrojov.")]

        fake_client = _FakeGenAIClient(responses=loop_responses)
        agent = LifeTrackerAgent(db, settings, genai_client=fake_client)
        reply = await agent.handle_user_message(user_text="Test limit", local_date="2026-12-03")
        assert "Ukončené" in reply
        # Final call has tools=None
        assert fake_client.models.calls[-1]["config"].tools is None
    finally:
        await db.close()


async def test_telegram_whitelist_and_command_formatters(tmp_path: Path) -> None:
    assert is_authorized_update(None, 12345) is False
    assert is_authorized_update(SimpleNamespace(effective_user=None), 12345) is False
    assert is_authorized_update(SimpleNamespace(effective_user=SimpleNamespace(id=999)), 0) is False
    assert (
        is_authorized_update(SimpleNamespace(effective_user=SimpleNamespace(id=999)), 12345)
        is False
    )
    assert (
        is_authorized_update(SimpleNamespace(effective_user=SimpleNamespace(id=12345)), 12345)
        is True
    )

    chunks = split_telegram_message("slovo " * 1000, max_len=100)
    assert len(chunks) > 5
    assert all(len(c) <= 100 for c in chunks)

    db_path = tmp_path / "bot_fmt.db"
    db = await init_db(str(db_path))
    try:
        await db.execute(
            """
            INSERT INTO known_places (name, place_type, lat, lon, radius_m, created_at, updated_at)
            VALUES ('Areál Fontána', 'client_site', 49.2295, 19.3052, 300,
                    '2026-12-03T10:00:00Z', '2026-12-03T10:00:00Z')
            """
        )
        await db.execute(
            """
            INSERT INTO raw_gps_points (
                device_id, recorded_at, local_date, lat, lon, horizontal_accuracy_m, received_at
            ) VALUES ('iphone', '2026-12-03T14:00:00Z', '2026-12-03', 49.2296, 19.3051, 10.0,
                      '2026-12-03T14:01:00Z')
            """
        )
        await db.commit()

        settings = Settings(database_path=str(db_path))
        today_text = await format_today_snapshot(db, settings, target_date="2026-12-03")
        week_text = await format_week_summary(db, settings, as_of_date="2026-12-03")
        status_text = await format_system_status(db, settings, enable_nominatim=False)
        assert "Prehľad dňa 2026-12-03" in today_text
        assert "Týždenný prehľad" in week_text
        assert "Stav systému LifeTracker" in status_text
        assert "• iPhone GPS:" in status_text
        assert "(Areál Fontána)" in status_text
        assert "• PC:" in status_text
        assert "• Laptop:" in status_text
        assert "PC doma" not in status_text
        assert "Notebook v teréne" not in status_text
        assert "aktualizovaná:" in status_text
    finally:
        await db.close()


async def test_morning_wakeup_catchup_and_scheduler(tmp_path: Path) -> None:
    db = await init_db(str(tmp_path / "sched.db"))
    try:
        settings = Settings(
            database_path=str(tmp_path / "sched.db"),
            gemini_api_key="test-key",
            morning_catchup_fallback_hour=9,
            morning_catchup_fallback_minute=30,
        )
        sent_messages: list[str] = []

        async def fake_send(text: str) -> None:
            sent_messages.append(text)

        # Insert today's Garmin sleep ending at 07:00 Europe/Bratislava (= 06:00 UTC in December)
        await db.execute(
            """
            INSERT INTO garmin_metrics_daily (calendar_date, sleep_end_at, updated_at)
            VALUES ('2026-12-04', '2026-12-04T06:00:00Z', '2026-12-04T06:05:00Z')
            """
        )
        await db.commit()

        fake_client = _FakeGenAIClient(
            responses=[
                _make_text_response("Dobré ráno, poďme uzavrieť včerajšok."),
                _make_text_response("Fallback správa."),
            ]
        )
        agent = LifeTrackerAgent(db, settings, genai_client=fake_client)

        # 07:10 local (06:10Z) -> only 10 min after wake-up (< 15 min buffer) -> must NOT fire
        fired_early = await run_morning_wakeup_catchup(
            db, settings, agent, fake_send, now_utc=datetime(2026, 12, 4, 6, 10, tzinfo=UTC)
        )
        assert fired_early is False
        assert sent_messages == []

        # 07:20 local (06:20Z) -> >= 15 min buffer -> MUST fire once
        fired_ready = await run_morning_wakeup_catchup(
            db, settings, agent, fake_send, now_utc=datetime(2026, 12, 4, 6, 20, tzinfo=UTC)
        )
        assert fired_ready is True
        assert len(sent_messages) == 1

        # Subsequent poll at 08:00 local -> must NOT nag twice
        fired_dup = await run_morning_wakeup_catchup(
            db, settings, agent, fake_send, now_utc=datetime(2026, 12, 4, 7, 0, tzinfo=UTC)
        )
        assert fired_dup is False
        assert len(sent_messages) == 1

        # Fallback test on a day with no sleep_end_at: fires at 09:30 local (08:30Z)
        fired_fallback = await run_morning_wakeup_catchup(
            db, settings, agent, fake_send, now_utc=datetime(2026, 12, 5, 8, 30, tzinfo=UTC)
        )
        assert fired_fallback is True
        assert len(sent_messages) == 2

        scheduler = create_scheduler(db, settings, agent, fake_send)
        job_ids = {job.id for job in scheduler.get_jobs()}
        assert job_ids == {
            "morning_wakeup_catchup_06_10",
            "morning_wakeup_catchup_11_00",
            "garmin_morning_sync",
            "evening_pre_review",
            "evening_daily_review",
            "sunday_weekly_digest",
            "nightly_gdrive_export",
        }
    finally:
        await db.close()


async def test_plain_text_status_command_dispatches_locally_without_gemini(tmp_path: Path) -> None:
    from telegram.ext import MessageHandler

    from app.bot.telegram_bot import build_telegram_application

    db_path = tmp_path / "bot_dispatch.db"
    db = await init_db(str(db_path))
    try:
        settings = Settings(
            database_path=str(db_path),
            telegram_bot_token="123456:TESTTOKEN",
            allowed_telegram_user_id=777,
        )
        fake_client = _FakeGenAIClient(responses=[])
        agent = LifeTrackerAgent(db, settings, genai_client=fake_client)
        tg_app = build_telegram_application(settings, db, agent)

        text_handler = next(
            h for h in tg_app.handlers[0] if isinstance(h, MessageHandler)
        )

        replies: list[str] = []

        class _FakeMsg:
            text = "/status"

            async def reply_text(self, chunk: str) -> None:
                replies.append(chunk)

        fake_update = SimpleNamespace(
            effective_user=SimpleNamespace(id=777),
            effective_chat=None,
            effective_message=_FakeMsg(),
        )
        fake_ctx = SimpleNamespace(args=[], bot=None)
        await text_handler.callback(fake_update, fake_ctx)

        assert len(replies) == 1
        assert "Stav systému LifeTracker" in replies[0]
        assert fake_client.models.calls == []
    finally:
        await db.close()


async def test_developer_log_redaction_and_today_ux_improvements(tmp_path: Path) -> None:
    import json

    from app.bot.telegram_bot import format_today_snapshot
    from app.logging_setup import read_recent_logs, redact_secrets

    secret_line = (
        "POST https://api.telegram.org/bot123456:ABCDEF_secret_token_12345/getUpdates "
        "Authorization: Bearer abcdef123456 ApiKey GCDC_xyz AIzaSyAbcdefghijklmnop12345"
    )
    redacted = redact_secrets(secret_line)
    assert "ABCDEF_secret_token_12345" not in redacted
    assert "abcdef123456" not in redacted
    assert "GCDC_xyz" not in redacted
    assert "AIzaSyAbcdefghijklmnop12345" not in redacted
    assert "bot[REDACTED]" in redacted

    log_file = tmp_path / "lifetracker.log"
    log_file.write_text(f"2026-12-04 INFO line1\n{secret_line}\n", encoding="utf-8")
    tail = read_recent_logs(log_file, lines=10)
    assert "ABCDEF_secret_token_12345" not in tail
    assert "Posledných 2 riadkov logu" in tail

    db_path = tmp_path / "today_ux.db"
    db = await init_db(str(db_path))
    try:
        from datetime import timedelta
        from zoneinfo import ZoneInfo

        now_utc = datetime.now(UTC)
        today_local = now_utc.astimezone(ZoneInfo("Europe/Bratislava")).date().isoformat()
        t1 = (now_utc - timedelta(minutes=8)).strftime("%Y-%m-%dT%H:%M:%SZ")
        t2 = (now_utc - timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M:%SZ")

        # 2 GPS points spanning 8 minutes (< 15 min stay threshold) + PC + Laptop + Garmin BB
        await db.execute(
            """
            INSERT INTO raw_gps_points (
                device_id, recorded_at, local_date, lat, lon, horizontal_accuracy_m, received_at
            ) VALUES
            ('iphone', ?, ?, 49.2, 19.3, 10.0, ?),
            ('iphone', ?, ?, 49.2, 19.3, 10.0, ?)
            """,
            (t1, today_local, t1, t2, today_local, t2),
        )
        await db.execute(
            """
            INSERT INTO raw_pc_events (
                device_id, bucket_type, started_at, duration_seconds, local_date,
                app_name, window_title, is_afk, received_at
            ) VALUES ('laptop-field', 'window', ?, 4500, ?,
                      'Code.exe', 'LifeTracker', 0, ?)
            """,
            (t1, today_local, t2),
        )
        await db.execute(
            """
            INSERT INTO garmin_raw_daily (calendar_date, endpoint_type, payload_json, fetched_at)
            VALUES (?, 'body_battery', ?, ?)
            """,
            (
                today_local,
                json.dumps(
                    [
                        {
                            "bodyBatteryValuesArray": [
                                [1796385600000, 58],
                                [1796390400000, 27],
                            ]
                        }
                    ]
                ),
                t2,
            ),
        )
        await db.execute(
            """
            INSERT INTO garmin_metrics_daily (
                calendar_date, body_battery_morning_max, body_battery_min, stress_avg, updated_at
            ) VALUES (?, 58, 17, 25, ?)
            """,
            (today_local, t2),
        )
        await db.commit()

        settings = Settings(database_path=str(db_path))
        today_text = await format_today_snapshot(
            db, settings, target_date=today_local, enable_nominatim=False
        )
        assert "Zatiaľ 2 GPS bodov" in today_text
        assert "od 15 min" in today_text
        assert "• Laptop: 1 h 15 min aktívne" in today_text
        assert "teraz 27" in today_text
    finally:
        await db.close()
