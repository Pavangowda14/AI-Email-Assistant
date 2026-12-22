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
    # Longest wait for one agent step (a model reply or a tool call). Past it, the main
    # model switches to the fallback; the fallback fails the attempt and the job retries.
    agent_step_timeout_seconds: float = 45
    agent_fallback_step_timeout_seconds: float = 90
    # Longest a whole job may take, so one stuck email can't block the worker.
    job_timeout_seconds: float = 240

    # Web search for the agent (tavily.com). Empty disables the search tool.
    tavily_api_key: str = ""
    # Each search adds a model round trip (a few seconds) and costs a Tavily credit.
    max_searches_per_email: int = 2

    # Added under every reply the agent sends.
    agent_signature: str = "Best regards,\nAI Email Assistant"

    # Comma-separated senders or domains; empty means reply to anyone.
    allowed_senders: str = ""
    # Emails answered per sender per hour, and in total per day (UTC). The rest are skipped.
    max_emails_per_sender_per_hour: int = 100
    max_emails_per_day: int = 100
    # Replies go to everyone on the email, unless it has more recipients than this.
    max_reply_all_recipients: int = 10

    @property
    def allowed_sender_list(self) -> list[str]:
        return [s.strip().lower() for s in self.allowed_senders.split(",") if s.strip()]


@lru_cache
def get_settings() -> Settings:
    return Settings()
