"""Celery app. Run the worker and the scheduler with:

    uv run celery -A app.worker.celery_app worker --beat --pool=solo --loglevel=info
"""

from celery import Celery
from celery.signals import worker_ready

from app.config import get_settings

celery_app = Celery(
    "email_agent",
    broker=get_settings().redis_url,
    include=["app.worker.tasks"],
)
celery_app.conf.update(
    # Remove a task from the queue only once it has finished, so a crash doesn't lose it.
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    # Take one task at a time: agent runs are slow and the model has rate limits.
    worker_prefetch_multiplier=1,
    timezone="UTC",
    beat_schedule={
        "sweep-stuck-jobs": {
            "task": "app.worker.tasks.sweep_stuck_jobs",
            "schedule": 300.0,  # every 5 minutes
        },
    },
)


@worker_ready.connect
def _create_tables(**_):
    from app.models import create_tables

    create_tables()
