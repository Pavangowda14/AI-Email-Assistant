"""Shared AgentMail client."""

from functools import lru_cache

from agentmail import AgentMail

from app.config import get_settings


@lru_cache
def get_agentmail() -> AgentMail:
    api_key = get_settings().agentmail_api_key
    if not api_key:
        raise RuntimeError("AGENTMAIL_API_KEY is not set")
    return AgentMail(api_key=api_key)
