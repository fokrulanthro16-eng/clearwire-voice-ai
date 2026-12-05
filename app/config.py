from functools import lru_cache
from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


def _strip_scheme(url_or_host: str) -> str:
    value = (url_or_host or "localhost:8000").strip()
    for prefix in ("https://", "http://", "wss://", "ws://"):
        if value.lower().startswith(prefix):
            value = value[len(prefix):]
    return value.rstrip("/")


class Settings(BaseSettings):
    """Application settings loaded from environment variables and .env."""

    APP_HOST: str = "0.0.0.0"
    APP_PORT: int = 8000
    PUBLIC_BASE_URL: str = "http://localhost:8000"
    PUBLIC_HOST: str = ""
    DATABASE_PATH: str = "clearwire.db"

    GEMINI_API_KEY: str = ""
    GEMINI_MODEL: str = "gemini-3.1-flash-lite"

    TWILIO_ACCOUNT_SID: str = ""
    TWILIO_AUTH_TOKEN: str = ""
    TWILIO_PHONE_NUMBER: str = "+14015861535"
    TWILIO_MESSAGING_SERVICE_SID: str = ""
    TWILIO_API_KEY_SID: str = ""
    TWILIO_API_KEY_SECRET: str = ""

    DRY_RUN_TWILIO: bool = True
    VALIDATE_TWILIO_SIGNATURE: bool = False
    ENFORCE_TWILIO_SIGNATURE: bool | None = None
    JUDGE_PASSCODE: str = "2027"
    RATE_LIMIT_CALLS_PER_HOUR: int = 3
    BROWSER_RATE_LIMIT_CALLS_PER_HOUR: int = 20
    MAX_PIN_ATTEMPTS: int = 2

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    @model_validator(mode="after")
    def _sync_compat_fields(self) -> "Settings":
        if not self.PUBLIC_HOST:
            self.PUBLIC_HOST = _strip_scheme(self.PUBLIC_BASE_URL)
        if self.ENFORCE_TWILIO_SIGNATURE is not None:
            self.VALIDATE_TWILIO_SIGNATURE = bool(self.ENFORCE_TWILIO_SIGNATURE)
        return self

    @property
    def effective_public_host(self) -> str:
        return _strip_scheme(self.PUBLIC_HOST or self.PUBLIC_BASE_URL)

    @property
    def effective_public_base_url(self) -> str:
        raw = (self.PUBLIC_BASE_URL or "").strip().rstrip("/")
        if raw.startswith("https://") or raw.startswith("http://"):
            return raw
        host = self.effective_public_host
        scheme = "http" if host.startswith("localhost") or host.startswith("127.0.0.1") else "https"
        return f"{scheme}://{host}"

    @property
    def validate_signature(self) -> bool:
        return bool(self.VALIDATE_TWILIO_SIGNATURE or self.ENFORCE_TWILIO_SIGNATURE)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached application settings."""
    return Settings()
