"""SYNTHETIC: the local Celery app, standing in for the host's. Shows the two
things a host adds to its own Celery app: the Assistant's tasks, and the Beat
entry for periodic recovery.

    celery -A dev.worker worker --concurrency 4
    celery -A dev.worker beat

ASSISTANT_BROKER_URL (RabbitMQ). ASSISTANT_RECOVERY_INTERVAL_S: how often Beat
runs expire_stale (default 30).
"""

import os

from celery import Celery

from assistant.presentation.tasks import EXPIRE_STALE

RECOVERY_INTERVAL_S = float(os.environ.get("ASSISTANT_RECOVERY_INTERVAL_S", "30"))

app = Celery("assistant_dev", broker=os.environ.get("ASSISTANT_BROKER_URL", "amqp://guest:guest@localhost//"),
             include=["assistant.presentation.tasks"])
app.conf.update(
    task_default_queue="assistant",
    task_ignore_result=True,
    worker_prefetch_multiplier=1,  # a long execution never holds other messages hostage
    broker_transport_options={"confirm_publish": True},
    broker_connection_retry_on_startup=True,
    worker_hijack_root_logger=False,
    beat_schedule={"assistant-expire-stale": {
        "task": EXPIRE_STALE, "schedule": RECOVERY_INTERVAL_S,
        "options": {"expires": RECOVERY_INTERVAL_S}}},  # runs missed while no worker was up are dropped
)

if os.environ.get("ASSISTANT_DATABASE_URL"):  # the worker; Beat only publishes
    from .wiring import configure_from_env

    configure_from_env()
