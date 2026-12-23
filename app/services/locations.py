from datetime import datetime, timezone

from fastapi import HTTPException
from redis.exceptions import RedisError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.redis_client import get_redis, key
from app.models import Rider


def ingest_rider_location(db: Session, rider_id: str, lat: float, lng: float, heading: float | None = None, speed_kmh: float | None = None) -> dict:
    now = datetime.now(timezone.utc)
    client = get_redis()
    try:
        pipe = client.pipeline(transaction=True)
        pipe.geoadd(key("riders:geo"), (lng, lat, rider_id))
        pipe.zadd(key("riders:last_seen"), {rider_id: now.timestamp()})
        pipe.hset(
            key(f"rider:location:{rider_id}"),
            mapping={
                "lat": lat,
                "lng": lng,
                "heading": "" if heading is None else heading,
                "speed_kmh": "" if speed_kmh is None else speed_kmh,
                "updated_at": now.timestamp(),
            },
        )
        pipe.expire(key(f"rider:location:{rider_id}"), settings.rider_offline_seconds * 3)
        pipe.execute()
    except RedisError as exc:
        raise HTTPException(status_code=503, detail="Location service is temporarily unavailable") from exc

    # Keep a durable snapshot, but throttle PostgreSQL writes. Redis GEO is the
    # high-frequency location store used by dispatch and tracking.
    persisted_at = client.get(key(f"rider:location-persisted:{rider_id}"))
    if not persisted_at or now.timestamp() - float(persisted_at) >= settings.location_db_persist_seconds:
        rider = db.get(Rider, rider_id)
        if rider:
            rider.last_lat = lat
            rider.last_lng = lng
            rider.last_location_at = now
            db.commit()
            client.set(key(f"rider:location-persisted:{rider_id}"), now.timestamp(), ex=settings.location_db_persist_seconds * 2)

    # Notify tracking sessions for active orders assigned to this rider.
    # Cache active order IDs in Redis for 30s to avoid hitting PostgreSQL on every 5s ping.
    active_cache_key = key(f"rider:active_orders:{rider_id}")
    cached_orders = client.get(active_cache_key)
    if cached_orders is not None:
        active_order_ids = [oid for oid in cached_orders.split(",") if oid]
    else:
        from sqlalchemy import select
        from app.models import Order

        active_order_ids = db.scalars(
            select(Order.id).where(
                Order.assigned_rider_id == rider_id,
                Order.status.in_(["READY", "PICKED_UP"]),
            )
        ).all()
        client.set(active_cache_key, ",".join(active_order_ids), ex=30)

    if active_order_ids:
        payload_json = __import__("json").dumps(
            {"type": "rider.location", "rider_id": rider_id, "lat": lat, "lng": lng, "at": now.isoformat()}
        )
        for order_id in active_order_ids:
            client.publish(key(f"tracking:order:{order_id}"), payload_json)
    return {"rider_id": rider_id, "lat": lat, "lng": lng, "recorded_at": now.isoformat()}


def invalidate_rider_active_orders_cache(rider_id: str | None) -> None:
    """Invalidate the cached active-order list for a rider after assignment or completion."""
    if not rider_id:
        return
    try:
        get_redis().delete(key(f"rider:active_orders:{rider_id}"))
    except RedisError:
        return


def get_rider_location(rider_id: str) -> dict | None:
    try:
        data = get_redis().hgetall(key(f"rider:location:{rider_id}"))
    except RedisError:
        return None
    if not data or "lat" not in data or "lng" not in data:
        return None
    updated = float(data.get("updated_at", 0))
    if datetime.now(timezone.utc).timestamp() - updated > settings.rider_offline_seconds:
        return None
    return {
        "lat": float(data["lat"]),
        "lng": float(data["lng"]),
        "heading": float(data["heading"]) if data.get("heading") else None,
        "speed_kmh": float(data["speed_kmh"]) if data.get("speed_kmh") else None,
        "updated_at": datetime.fromtimestamp(updated, timezone.utc).isoformat(),
    }
