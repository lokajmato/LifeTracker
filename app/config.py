"""Application configuration loaded from environment variables or .env."""

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """LifeTracker runtime settings validated via pydantic-settings."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Core app & database
    app_timezone: str = "Europe/Bratislava"
    database_path: str = "./data/lifetracker.db"
    log_level: str = "INFO"

    # Write-only ingest tokens (per device)
    ingest_token_iphone: str = ""
    ingest_token_pc_home: str = ""
    ingest_token_laptop_field: str = ""
    ingest_rate_limit_per_minute: int = 60

    # Telegram bot (Long Polling)
    telegram_bot_token: str = ""
    allowed_telegram_user_id: int = 0

    # Gemini 4 Hydrogen
    gemini_api_key: str = ""
    gemini_model: str = "gemini-4-hydrogen"

    # Garmin Connect Personal API
    garmin_personal_api_key: str = ""

    # Review & catch-up schedule (Europe/Bratislava)
    evening_review_hour: int = 20
    evening_review_minute: int = 30
    morning_catchup_fallback_hour: int = 9
    morning_catchup_fallback_minute: int = 30
    weekly_review_day: str = "sun"
    weekly_review_hour: int = 19

    # Google Drive & Sheets export
    gdrive_token_path: str = "./secrets/gdrive_token.json"
    gdrive_spreadsheet_name: str = "LifeTracker_Log"

    # DuckDNS
    duckdns_subdomain: str = ""
    duckdns_token: str = ""

    def get_device_tokens(self) -> dict[str, str]:
        """Return mapping of device_id to configured non-empty Bearer token."""
        candidates = {
            "iphone": self.ingest_token_iphone.strip(),
            "pc-home": self.ingest_token_pc_home.strip(),
            "laptop-field": self.ingest_token_laptop_field.strip(),
        }
        return {device_id: token for device_id, token in candidates.items() if token}


@lru_cache
def get_settings() -> Settings:
    """Return cached Settings instance."""
    return Settings()
