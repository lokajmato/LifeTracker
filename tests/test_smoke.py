"""Phase 0 smoke tests for token generation and timezone support."""

from zoneinfo import ZoneInfo

from scripts.generate_tokens import TOKEN_ENV_KEYS, generate_device_tokens


def test_generate_device_tokens_format_and_uniqueness() -> None:
    """Each device token must be a distinct 64-char lowercase hex string (256-bit)."""
    tokens = generate_device_tokens()
    assert tuple(tokens.keys()) == TOKEN_ENV_KEYS
    assert len(set(tokens.values())) == len(TOKEN_ENV_KEYS)
    for token in tokens.values():
        assert len(token) == 64
        int(token, 16)


def test_europe_bratislava_timezone_available() -> None:
    """ZoneInfo('Europe/Bratislava') must resolve cleanly (requires tzdata on Windows)."""
    tz = ZoneInfo("Europe/Bratislava")
    assert tz.key == "Europe/Bratislava"
