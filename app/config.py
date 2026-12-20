"""Application settings, loaded from environment variables and .env."""

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_env: str = "local"
    log_level: str = "INFO"

    database_url: str = "postgresql+psycopg://agent:agent@localhost:5434/email_agent"
    redis_url: str = "redis://localhost:6379/0"

    agentmail_api_key: str = ""
    agentmail_inbox_id: str = ""
    agentmail_webhook_secret: str = ""

    gemini_api_key: str = ""
    gemini_model: str = "gemini-3.5-flash-lite"
    # Used only when the main model is rate-limited or overloaded. Empty disables it.
    gemini_fallback_model: str = "gemini-3.1-flash-lite"
    # How long to wait for the main model before switching to the fallback.
    gemini_primary_timeout_seconds: float = 30

    # Web search for the agent (tavily.com). Empty disables the search tool.
    tavily_api_key: str = ""
    # Each search adds a model round trip (a few seconds) and costs a Tavily credit.
    max_searches_per_email: int = 1

    # Added under every reply the agent sends.
    agent_signature: str = "Best regards,\nAI Email Assistant"

    # Comma-separated senders or domains; empty means reply to anyone.
    allowed_senders: str = ""

    @property
    def allowed_sender_list(self) -> list[str]:
        return [s.strip().lower() for s in self.allowed_senders.split(",") if s.strip()]


@lru_cache
def get_settings() -> Settings:
    return Settings()
