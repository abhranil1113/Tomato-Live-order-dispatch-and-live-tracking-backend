import json
import logging
import signal
import time
from datetime import datetime, timezone
from threading import Event

from redis.exceptions import RedisError
from sqlalchemy import or_, select

from app.core.config import settings
from app.core.database import SessionLocal
from app.core.redis_client import get_redis, key
from app.models import DispatchOffer, Order
from app.services.dispatch import dispatch_order, expire_offer, sweep_expired_offers
from app.services.queue import promote_due_jobs, relay_outbox

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("tomato-live-worker")
shutdown = Event()


def _signal_handler(signum, _frame):
    logger.info("Received signal %s; shutting down after current job", signum)
    shutdown.set()


def _process(message: str) -> None:
    job = json.loads(message)
    kind = job.get("kind")
    if kind == "dispatch_order":
        result = dispatch_order(job["order_id"])
    elif kind == "expire_offer":
        result = expire_offer(job["offer_id"], job.get("order_id"))
    else:
        logger.warning("Unknown job kind: %s", kind)
        return
    logger.info("Job %s result: %s", kind, result)


def _recover_ready_orders(batch_size: int = 100) -> int:
    """Recover READY orders whose outbox/Redis message was lost during a crash."""
    now = datetime.now(timezone.utc)
    active_offer_exists = select(DispatchOffer.id).where(
        DispatchOffer.order_id == Order.id,
        DispatchOffer.status.in_(["PENDING", "ACCEPTED"]),
    ).exists()
    with SessionLocal() as db:
        order_ids = db.scalars(
            select(Order.id)
            .where(
                Order.status == "READY",
                Order.assigned_rider_id.is_(None),
                or_(Order.dispatch_retry_at.is_(None), Order.dispatch_retry_at <= now),
                ~active_offer_exists,
            )
            .order_by(Order.ready_at)
            .limit(batch_size)
        ).all()
    offered = 0
    for order_id in order_ids:
        result = dispatch_order(order_id)
        if result.get("result") == "offered":
            offered += 1
    return offered


def cleanup_offline_riders() -> int:
    """Remove GEO/hash entries for riders whose last ping is older than 60s."""
    client = get_redis()
    cutoff = time.time() - settings.rider_offline_seconds
    stale_ids = client.zrangebyscore(key("riders:last_seen"), min="-inf", max=cutoff, start=0, num=1000)
    if not stale_ids:
        return 0
    pipe = client.pipeline(transaction=True)
    pipe.zrem(key("riders:last_seen"), *stale_ids)
    pipe.zrem(key("riders:geo"), *stale_ids)
    for rider_id in stale_ids:
        pipe.delete(key(f"rider:location:{rider_id}"))
    pipe.execute()
    return len(stale_ids)


def run() -> None:
    signal.signal(signal.SIGTERM, _signal_handler)
    signal.signal(signal.SIGINT, _signal_handler)
    logger.info("Tomato Live dispatch worker started")
    last_sweep = 0.0
    last_presence_cleanup = 0.0
    last_scheduled_poll = 0.0
    last_retention_cleanup = 0.0
    while not shutdown.is_set():
        try:
            relay_outbox(settings.worker_batch_size)
            promote_due_jobs(settings.worker_batch_size)
            if time.monotonic() - last_presence_cleanup >= 10:
                cleaned = cleanup_offline_riders()
                if cleaned:
                    logger.info("Marked %s stale riders offline", cleaned)
                last_presence_cleanup = time.monotonic()
            if time.monotonic() - last_sweep >= 5:
                expired = sweep_expired_offers(settings.worker_batch_size)
                recovered = _recover_ready_orders(settings.worker_batch_size)
                if expired or recovered:
                    logger.info("Recovery sweep: expired=%s recovered=%s", expired, recovered)
                last_sweep = time.monotonic()
            if time.monotonic() - last_scheduled_poll >= settings.scheduled_job_poll_seconds:
                try:
                    from app.services.scheduler import process_due_scheduled_jobs
                    ran = process_due_scheduled_jobs(settings.scheduled_job_batch_size)
                    if ran:
                        logger.info("Processed %s scheduled job(s)", ran)
                except Exception:
                    logger.exception("Scheduled job processing error; dispatch worker continues")
                last_scheduled_poll = time.monotonic()
            if time.monotonic() - last_retention_cleanup >= settings.notification_cleanup_interval_seconds:
                try:
                    from app.services.scheduler import cleanup_old_notifications
                    deleted = cleanup_old_notifications(settings.notification_retention_days)
                    if deleted:
                        logger.info("Retention cleanup deleted %s old notification(s)", deleted)
                except Exception:
                    logger.exception("Retention cleanup error; dispatch worker continues")
                last_retention_cleanup = time.monotonic()
            item = get_redis().brpop(key("jobs:queue"), timeout=max(1, int(settings.worker_poll_seconds)))
            if item:
                _process(item[1])
        except RedisError as exc:
            logger.exception("Redis unavailable in worker: %s", exc)
            shutdown.wait(2)
        except Exception:
            logger.exception("Worker loop error; continuing")
            shutdown.wait(1)
    logger.info("Worker stopped cleanly")


if __name__ == "__main__":
    run()
