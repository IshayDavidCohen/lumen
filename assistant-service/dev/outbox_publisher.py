"""SYNTHETIC: local stand-in for the existing production outbox publisher.

    python -m dev.outbox_publisher

Each pass locks a batch of unpublished events (FOR UPDATE SKIP LOCKED, so
several publishers can run) and sends each as a Celery task call with
task_id = the event's task_id, waiting for the broker's publisher
confirmation. An event is marked published only after the broker confirmed
it; otherwise it stays pending with capped exponential backoff. Delivery is at
least once: the task's claim makes duplicates harmless.

ASSISTANT_OUTBOX_DATABASE_URL (synthetic_outbox_publisher), ASSISTANT_BROKER_URL.
"""

import logging
import os
import time

import psycopg

from .worker import app as celery_app

log = logging.getLogger(__name__)


def backoff(attempt: int, initial: float = 0.5, cap: float = 30) -> float:
    return min(cap, initial * 2 ** min(attempt, 30))


def publish_pending(conn: psycopg.Connection, batch: int = 50) -> int:
    """One pass. Returns how many events were published."""
    published = 0
    with conn.transaction():
        events = conn.execute(
            "SELECT id, task_id, task, args, attempts FROM synthetic_outbox.events "
            "WHERE published_at IS NULL AND next_attempt_at <= clock_timestamp() "
            "ORDER BY id LIMIT %s FOR UPDATE SKIP LOCKED", (batch,)).fetchall()
        for event_id, task_id, task, args, attempts in events:
            try:
                celery_app.send_task(task, args=args, task_id=task_id, retry=False)
            except Exception as exc:  # broker down or the publish was not confirmed
                delay = backoff(attempts)
                log.warning("event %s not published (%s); retrying in %.1f s", task_id, type(exc).__name__, delay)
                conn.execute("UPDATE synthetic_outbox.events SET attempts = attempts + 1, last_error = %s, "
                             "next_attempt_at = clock_timestamp() + make_interval(secs => %s) WHERE id = %s",
                             (str(exc)[:300], delay, event_id))
            else:
                conn.execute("UPDATE synthetic_outbox.events SET published_at = clock_timestamp(), "
                             "last_error = NULL WHERE id = %s", (event_id,))
                published += 1
    return published


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    failures = 0
    while True:
        try:
            with psycopg.connect(os.environ["ASSISTANT_OUTBOX_DATABASE_URL"], connect_timeout=5) as conn:
                failures = 0
                while True:
                    if not publish_pending(conn):
                        time.sleep(0.2)
        except psycopg.OperationalError as exc:
            failures += 1
            delay = backoff(failures)
            log.warning("outbox database unavailable (%s); retrying in %.1f s", type(exc).__name__, delay)
            time.sleep(delay)


if __name__ == "__main__":
    main()
