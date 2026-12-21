"""Limits on how many emails the agent answers, so nobody can use up the model quota.

The inbox address is public: a spammer, or a loop with another bot that doesn't mark its
emails as automatic, could otherwise burn the daily Gemini requests and Tavily credits.
Counters live in Redis and expire on their own.
"""

import logging
from datetime import UTC, datetime
from functools import lru_cache

import redis

from app.config import get_settings

logger = logging.getLogger(__name__)


@lru_cache
def _redis() -> redis.Redis:
    return redis.Redis.from_url(get_settings().redis_url)


def _count(key: str, ttl_seconds: int) -> int:
    pipe = _redis().pipeline()
    pipe.incr(key)
    pipe.expire(key, ttl_seconds, nx=True)  # start the window on the first email only
    return pipe.execute()[0]


def over_limit(sender: str) -> str | None:
    """Count this email, and return why it must not be answered, or None.

    Call it once per new email (not for duplicate webhooks), so retries aren't counted.
    """
    settings = get_settings()
    now = datetime.now(UTC)
    try:
        per_sender = _count(f"ratelimit:sender:{sender}:{now:%Y%m%d%H}", 3600)
        per_day = _count(f"ratelimit:all:{now:%Y%m%d}", 86400)
    except redis.RedisError:
        # Without Redis the queue is down too; don't drop the email over a counter.
        logger.exception("Rate limit check failed; allowing the email")
        return None
    if per_sender > settings.max_emails_per_sender_per_hour:
        return "sender over the hourly limit"
    if per_day > settings.max_emails_per_day:
        return "daily limit reached"
    return None
