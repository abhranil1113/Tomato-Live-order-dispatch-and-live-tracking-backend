from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.redis_client import get_redis, key
from app.models import DispatchOffer, Order, Rider
from redis.exceptions import RedisError


def calculate_surge_multiplier(db: Session, restaurant_id: str, restaurant_lat: float, restaurant_lng: float) -> float:
    """A simple zone-level demand/supply multiplier, capped by configuration."""
    now = datetime.now(timezone.utc)
    demand = db.scalar(
        select(func.count(Order.id)).where(
            Order.restaurant_id == restaurant_id,
            Order.status.in_(["PLACED", "ACCEPTED", "READY"]),
            Order.created_at >= now - timedelta(minutes=15),
        )
    ) or 0

    supply = 0
    try:
        # Redis GEO returns the nearby rider IDs. Presence is checked separately
        # because GEO members can remain after a rider stops sending pings.
        ids = get_redis().georadius(
            key("riders:geo"), restaurant_lng, restaurant_lat, 3, unit="km", count=500
        )
        if ids:
            scores = get_redis().zmscore(key("riders:last_seen"), ids)
            cutoff = now.timestamp() - settings.rider_offline_seconds
            supply = sum(1 for score in scores if score is not None and float(score) >= cutoff)
    except (RedisError, OSError):
        supply = db.scalar(
            select(func.count(Rider.id)).where(
                Rider.is_available.is_(True),
                Rider.last_location_at >= now - timedelta(seconds=settings.rider_offline_seconds),
            )
        ) or 0

    if demand <= supply or demand == 0:
        return 1.0
    pressure = (demand - supply) / max(supply, 1)
    multiplier = 1.0 + min(0.5, pressure * 0.10)
    return round(min(settings.max_surge_multiplier, multiplier), 2)
