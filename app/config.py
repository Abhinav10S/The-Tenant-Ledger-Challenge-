from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application settings loaded from environment variables or defaults."""

    model_config = SettingsConfigDict(env_prefix="LEDGER_", extra="ignore")

    database_url: str = "sqlite:///./ledger.db"
    max_bulk_rows: int = 5000
    large_amount_default_major: int = 100_000
    allow_overdraft: bool = False
    max_backdate_days: int = 3650
    rate_limit_per_minute: int = 300


settings = Settings()
