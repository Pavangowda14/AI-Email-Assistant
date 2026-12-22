"""AgentMail webhook: record the email as a job and hand it to the worker.

The webhook must answer AgentMail quickly. Slow work (fetching the email, reading
attachments, the LLM, sending the reply) happens in the Celery worker.
"""

import json
import logging
from email.utils import parseaddr

from fastapi import APIRouter, HTTPException, Request
from sqlalchemy import update
from sqlalchemy.dialects.postgresql import insert
from starlette.concurrency import run_in_threadpool
from svix.webhooks import Webhook, WebhookVerificationError

from app.agent.guardrails import skip_reason
from app.config import get_settings
from app.db import SessionLocal
from app.models import EmailJob, JobStatus
from app.services.rate_limit import over_limit
from app.worker.tasks import process_email_job

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/webhooks", tags=["webhooks"])


def verify_signature(raw_body: bytes, headers: dict[str, str]) -> None:
    """Reject requests that weren't signed by AgentMail (Svix)."""
    settings = get_settings()
    secret = settings.agentmail_webhook_secret
    if not secret:
        # Fail closed: without the secret anyone could post fake emails. Local only.
        if settings.app_env != "local":
            logger.error("AGENTMAIL_WEBHOOK_SECRET is not set; rejecting the webhook")
            raise HTTPException(status_code=503, detail="Webhook secret not configured")
        logger.warning("AGENTMAIL_WEBHOOK_SECRET not set; skipping the check (local only)")
        return
    try:
        Webhook(secret).verify(raw_body, headers)
    except WebhookVerificationError as exc:
        raise HTTPException(status_code=401, detail="Invalid webhook signature") from exc


def create_job(event_id: str, message: dict, skip: str | None) -> int | None:
    """Insert the job, or do nothing if this event was seen before. Returns the new id."""
    with SessionLocal() as db:
        job_id = db.execute(
            insert(EmailJob)
            .values(
                event_id=event_id,
                inbox_id=message["inbox_id"],
                message_id=message["message_id"],
                thread_id=message["thread_id"],
                status=JobStatus.SKIPPED if skip else JobStatus.QUEUED,
                error=skip,
            )
            # The unique event_id makes a retried webhook a no-op, even if two arrive at once.
            .on_conflict_do_nothing(index_elements=["event_id"])
            .returning(EmailJob.id)
        ).scalar_one_or_none()
        db.commit()
    return job_id


def apply_rate_limit(job_id: int, sender: str) -> str | None:
    """Count the new email; if it's over a limit, mark its job skipped. Returns the reason."""
    reason = over_limit(sender)
    if reason:
        with SessionLocal() as db:
            db.execute(
                update(EmailJob)
                .where(EmailJob.id == job_id)
                .values(status=JobStatus.SKIPPED, error=reason)
            )
            db.commit()
    return reason


@router.post("/agentmail")
async def agentmail_webhook(request: Request) -> dict:
    # The signature covers the exact bytes sent, so read the raw body before parsing JSON.
    raw_body = await request.body()
    verify_signature(raw_body, dict(request.headers))

    event = json.loads(raw_body)
    if event.get("event_type") != "message.received":
        return {"status": "ignored", "event_type": event.get("event_type")}

    message = event["message"]
    settings = get_settings()
    # An AgentMail account can have several inboxes; answer only on ours.
    if message.get("inbox_id", "").lower() != settings.agentmail_inbox_id.lower():
        logger.info("Ignoring an email for another inbox: %s", message.get("inbox_id"))
        return {"status": "ignored", "reason": "other inbox"}
    # Guardrails before the LLM: our own mail, automated senders, bulk mail, allowlist.
    # Skipped emails are still recorded, so "why wasn't I answered?" has an answer.
    skip = skip_reason(message, message["inbox_id"], settings.allowed_sender_list)

    job_id = await run_in_threadpool(create_job, event["event_id"], message, skip)
    if job_id is None:
        logger.info("Duplicate webhook for event %s, ignored", event["event_id"])
        return {"status": "duplicate"}
    if not skip:
        # Counted after the duplicate check, so a retried webhook isn't counted twice.
        sender = parseaddr(message.get("from") or "")[1].lower()
        skip = await run_in_threadpool(apply_rate_limit, job_id, sender)
    if skip:
        logger.info("Job %s skipped: %s", job_id, skip)
        return {"status": "skipped", "reason": skip}

    try:
        # Publishing to Redis is blocking I/O, so keep it off the event loop too.
        await run_in_threadpool(process_email_job.delay, job_id)
    except Exception:
        # The job row is saved as queued, so the sweeper will enqueue it later.
        logger.exception("Could not enqueue job %s; the sweeper will retry it", job_id)
    logger.info("Job %s queued for %r", job_id, message.get("subject"))
    return {"status": "queued", "job_id": job_id}
