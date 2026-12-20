"""Database tables.

email_jobs holds identifiers and processing state only. The email content stays in
AgentMail: the worker fetches it when it processes the job.
"""

from datetime import datetime

from sqlalchemy import DateTime, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base, engine


class JobStatus:
    QUEUED = "queued"
    PROCESSING = "processing"
    REPLIED = "replied"
    SKIPPED = "skipped"
    FAILED = "failed"


class EmailJob(Base):
    __tablename__ = "email_jobs"

    id: Mapped[int] = mapped_column(primary_key=True)
    # Same on every webhook retry, so a retried webhook can't create a second job.
    event_id: Mapped[str] = mapped_column(String(255), unique=True)
    inbox_id: Mapped[str] = mapped_column(String(255))
    message_id: Mapped[str] = mapped_column(String(512))
    thread_id: Mapped[str] = mapped_column(String(255), index=True)

    status: Mapped[str] = mapped_column(String(20), default=JobStatus.QUEUED, index=True)
    # Last error, or the guardrail's reason for a skipped email.
    error: Mapped[str | None] = mapped_column(Text)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    agent_status: Mapped[str | None] = mapped_column(String(30))
    # AgentMail's id for the reply we sent: proof the user got an answer.
    reply_message_id: Mapped[str | None] = mapped_column(String(512))

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


def create_tables() -> None:
    """Create missing tables. Enough for now; Alembic migrations come later."""
    Base.metadata.create_all(bind=engine)
