"""Background work: answer one email job, and recover jobs that got stuck.

The database is the source of truth; a queue message only says "look at job N".
"""

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from email.utils import parseaddr

from sqlalchemy import func, select, update

from app.agent.email_agent import get_email_agent
from app.agent.formatting import compose_email
from app.config import get_settings
from app.db import SessionLocal
from app.models import EmailJob, JobStatus
from app.services.agentmail_client import get_agentmail
from app.services.attachments import load_documents
from app.services.generated_files import to_email_attachments
from app.services.inbound import to_incoming_email
from app.services.thread_history import load_thread_history
from app.worker.celery_app import celery_app

logger = logging.getLogger(__name__)

MAX_ATTEMPTS = 3
RETRY_DELAY_SECONDS = 60  # 1 minute after the first failure, 2 after the second
# Longer than the job time limit, so the sweeper never re-queues a job that is still running.
STUCK_AFTER = timedelta(minutes=10)
FAILURE_NOTICE = (
    "Hello,\n\n"
    "Sorry, I couldn't process your email because of a technical problem on my side. "
    "Please try sending it again a little later."
)

# One event loop for the life of the worker process. The Gemini client keeps
# connections tied to the loop it was first used on, so don't create a new loop per job.
_loop = asyncio.new_event_loop()


@celery_app.task(name="app.worker.tasks.process_email_job")
def process_email_job(job_id: int) -> str:
    if not _claim(job_id):
        # Already processing, done, or failed: a duplicate queue message. Nothing to do.
        return "skipped: not queued"
    with SessionLocal() as db:
        job = db.get(EmailJob, job_id)
        inbox_id, message_id, event_id = job.inbox_id, job.message_id, job.event_id
    try:
        agent_status, reply_id = _answer(inbox_id, message_id, event_id)
    except Exception as exc:
        logger.exception("Job %s failed", job_id)
        _record_failure(job_id, exc)
        return "error"
    with SessionLocal() as db:
        job = db.get(EmailJob, job_id)
        job.status, job.agent_status = JobStatus.REPLIED, agent_status
        job.reply_message_id, job.error = reply_id, None
        db.commit()
    logger.info("Job %s replied (agent status %s)", job_id, agent_status)
    return "replied"


def _claim(job_id: int) -> bool:
    """Move queued -> processing in one statement, so only one worker can win."""
    with SessionLocal() as db:
        claimed = db.execute(
            update(EmailJob)
            .where(EmailJob.id == job_id, EmailJob.status == JobStatus.QUEUED)
            .values(status=JobStatus.PROCESSING, attempts=EmailJob.attempts + 1)
            .returning(EmailJob.id)
        ).scalar_one_or_none()
        db.commit()
    return claimed is not None


def _answer(inbox_id: str, message_id: str, event_id: str) -> tuple[str, str]:
    """Fetch the email, run the agent, send the reply. Returns (agent status, reply id)."""
    client = get_agentmail()
    # The email content lives in AgentMail; we only stored its ids.
    message = client.inboxes.messages.get(inbox_id, message_id).model_dump(
        by_alias=True, mode="json"
    )
    documents, skipped = load_documents(inbox_id, message_id, message.get("attachments") or [])
    # The thread's memory is AgentMail, not this process, so any worker can answer.
    history, earlier_files = load_thread_history(
        inbox_id, message["thread_id"], message_id, message["timestamp"]
    )
    email = to_incoming_email(message, documents, skipped, history, earlier_files)
    logger.info(
        "Answering %r from %s: %d file(s), %d skipped, %d chars of history, %d earlier file(s)",
        email.subject, email.sender_email, len(documents), len(skipped),
        len(history), len(earlier_files),
    )
    # Celery's own time limits don't work with the solo pool, so enforce one here.
    # The AgentMail and download calls have their own HTTP timeouts.
    reply, sources = _loop.run_until_complete(
        asyncio.wait_for(get_email_agent().reply(email), get_settings().job_timeout_seconds)
    )
    attachments = to_email_attachments(reply.attachments)
    if attachments:
        logger.info("Attaching %s", ", ".join(a["filename"] for a in attachments))
    sent = client.inboxes.messages.reply(
        inbox_id=inbox_id,
        message_id=message_id,
        text=compose_email(reply, get_settings().agent_signature, sources),
        attachments=attachments or None,
        reply_all=_reply_all(message, inbox_id),
        # Same key on every retry, so AgentMail never sends this reply twice.
        idempotency_key=event_id,
    )
    return reply.status, sent.message_id


def _reply_all(message: dict, inbox_id: str) -> bool:
    """Keep everyone on the thread in the loop, unless the list is suspiciously long.

    Without a cap, anyone could CC hundreds of addresses and use the agent to spam them.
    """
    recipients = {
        parseaddr(address)[1].lower()
        for address in (message.get("to") or []) + (message.get("cc") or [])
    } - {inbox_id.lower(), ""}
    limit = get_settings().max_reply_all_recipients
    if len(recipients) > limit:
        logger.warning("%d recipients (limit %d): replying to the sender only",
                       len(recipients), limit)
        return False
    return True


def _record_failure(job_id: int, exc: Exception) -> None:
    with SessionLocal() as db:
        job = db.get(EmailJob, job_id)
        job.error = f"{type(exc).__name__}: {exc}"[:2000]
        job.status = JobStatus.FAILED if job.attempts >= MAX_ATTEMPTS else JobStatus.QUEUED
        status, attempts = job.status, job.attempts
        db.commit()
    if status == JobStatus.QUEUED:
        process_email_job.apply_async((job_id,), countdown=RETRY_DELAY_SECONDS * attempts)
    else:
        _send_failure_notice(job_id)


def _send_failure_notice(job_id: int) -> None:
    """Tell the sender we couldn't answer, instead of leaving them with silence."""
    with SessionLocal() as db:
        job = db.get(EmailJob, job_id)
        if job.reply_message_id:  # an answer already went out
            return
        inbox_id, message_id, event_id = job.inbox_id, job.message_id, job.event_id
    try:
        sent = get_agentmail().inboxes.messages.reply(
            inbox_id=inbox_id,
            message_id=message_id,
            text=f"{FAILURE_NOTICE}\n\n{get_settings().agent_signature}",
            # Its own key: never sent twice, and never mistaken for the real answer.
            idempotency_key=f"{event_id}:failed",
        )
    except Exception:
        logger.exception("Job %s: could not send the failure notice", job_id)
        return
    with SessionLocal() as db:
        db.get(EmailJob, job_id).reply_message_id = sent.message_id
        db.commit()
    logger.info("Job %s failed; sent a failure notice to the sender", job_id)


@celery_app.task(name="app.worker.tasks.sweep_stuck_jobs")
def sweep_stuck_jobs() -> int:
    """Re-queue jobs that haven't moved for too long: a crashed worker or a lost message."""
    cutoff = datetime.now(UTC) - STUCK_AFTER
    to_requeue: list[int] = []
    gave_up: list[int] = []
    with SessionLocal() as db:
        stuck = db.scalars(
            select(EmailJob).where(
                EmailJob.status.in_([JobStatus.QUEUED, JobStatus.PROCESSING]),
                EmailJob.updated_at < cutoff,
            )
        ).all()
        for job in stuck:
            if job.status == JobStatus.PROCESSING and job.attempts >= MAX_ATTEMPTS:
                job.status = JobStatus.FAILED
                job.error = "The worker stopped while processing, and no attempts were left."
                gave_up.append(job.id)
            else:
                job.status = JobStatus.QUEUED
                to_requeue.append(job.id)
            job.updated_at = func.now()  # restart the clock, so it isn't swept again at once
        db.commit()
    for job_id in to_requeue:
        process_email_job.delay(job_id)
    for job_id in gave_up:
        _send_failure_notice(job_id)
    if stuck:
        logger.warning("Sweeper: re-queued %d job(s), %d failed", len(to_requeue),
                       len(stuck) - len(to_requeue))
    return len(to_requeue)
