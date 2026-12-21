import json
from datetime import datetime, timezone

from redis.exceptions import RedisError
from sqlalchemy import select

from app.core.database import SessionLocal
from app.core.redis_client import get_redis, key
from app.models import OutboxEvent


def relay_outbox(batch_size: int = 100) -> int:
    """Publish committed outbox rows to Redis. Consumers are idempotent."""
    published = 0
    with SessionLocal() as db:
        events = db.scalars(
            select(OutboxEvent)
            .where(OutboxEvent.published_at.is_(None))
            .order_by(OutboxEvent.created_at)
            .limit(batch_size)
            .with_for_update(skip_locked=True)
        ).all()
        if not events:
            return 0
        client = get_redis()
        for event in events:
            message = json.dumps({"kind": event.topic, **event.payload}, separators=(",", ":"))
            try:
                client.lpush(key("jobs:queue"), message)
            except RedisError:
                # Roll back so a later loop can publish this event again.
                db.rollback()
                return published
            event.published_at = datetime.now(timezone.utc)
            published += 1
        db.commit()
    return published


def promote_due_jobs(batch_size: int = 100) -> int:
    client = get_redis()
    now = datetime.now(timezone.utc).timestamp()
    due = client.zrangebyscore(key("jobs:delayed"), min="-inf", max=now, start=0, num=batch_size)
    promoted = 0
    for message in due:
        # ZREM is the claim operation; only one worker instance can promote a job.
        if client.zrem(key("jobs:delayed"), message):
            client.lpush(key("jobs:queue"), message)
            promoted += 1
    return promoted
