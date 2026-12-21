from datetime import datetime, timedelta, timezone
from uuid import uuid4

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import SessionLocal
from app.core.redis_client import get_redis, key
from app.models import DispatchOffer, Order, Restaurant, Rider
from app.services.common import haversine_km
from app.services.tracking import publish_order_event
from redis.exceptions import RedisError


def _nearby_rider_ids(order: Order, restaurant: Restaurant) -> list[tuple[str, float]]:
    """Return (rider_id, distance_km), nearest first; stale Redis members are ignored."""
    now_ts = datetime.now(timezone.utc).timestamp()
    try:
        client = get_redis()
        results = client.georadius(
            key("riders:geo"), restaurant.lng, restaurant.lat,
            settings.dispatch_radius_km, unit="km", withdist=True, sort="ASC", count=500,
        )
        output = []
        cutoff = now_ts - settings.rider_offline_seconds
        for rider_id, distance in results:
            last_seen = client.zscore(key("riders:last_seen"), rider_id)
            if last_seen is not None and float(last_seen) >= cutoff:
                output.append((str(rider_id), float(distance)))
        if output:
            return output
    except (RedisError, OSError):
        # Degraded fallback for local development or Redis cache loss.
        pass

    # Redis is primary. If it is empty (for example after cache recovery), use
    # only a recent PostgreSQL snapshot; never dispatch to a stale last location.
    with SessionLocal() as db:
        riders = db.scalars(
            select(Rider).where(
                Rider.is_available.is_(True),
                Rider.last_location_at.is_not(None),
                Rider.last_location_at >= datetime.now(timezone.utc) - timedelta(seconds=settings.rider_offline_seconds),
            )
        ).all()
        return sorted(
            [(r.id, haversine_km(restaurant.lat, restaurant.lng, r.last_lat, r.last_lng))
             for r in riders if r.last_lat is not None and r.last_lng is not None
             and haversine_km(restaurant.lat, restaurant.lng, r.last_lat, r.last_lng) <= settings.dispatch_radius_km],
            key=lambda item: item[1],
        )


def _is_batch_compatible(db: Session, existing_order: Order, new_order: Order, restaurant: Restaurant) -> bool:
    existing_restaurant = db.get(Restaurant, existing_order.restaurant_id)
    if not existing_restaurant:
        return False
    pickup_distance = haversine_km(restaurant.lat, restaurant.lng, existing_restaurant.lat, existing_restaurant.lng)
    dropoff_distance = haversine_km(
        existing_order.delivery_lat, existing_order.delivery_lng,
        new_order.delivery_lat, new_order.delivery_lng,
    )
    return pickup_distance <= 1.0 and dropoff_distance <= settings.batch_radius_km


def _score_candidate(distance_km: float, active_count: int, is_batch_compatible: bool) -> float:
    """Lower is better: balances proximity, current occupancy, and route batching."""
    occupancy_penalty_km = active_count * 1.5
    batch_bonus_km = 0.75 if is_batch_compatible else 0.0
    return distance_km + occupancy_penalty_km - batch_bonus_km


def dispatch_order(order_id: str) -> dict:
    """Create one expiring rider offer for a READY order, safely under races."""
    with SessionLocal() as db:
        order = db.scalar(select(Order).where(Order.id == order_id).with_for_update())
        if not order or order.status != "READY" or order.assigned_rider_id:
            return {"order_id": order_id, "result": "not_dispatchable"}

        now = datetime.now(timezone.utc)
        active_offer = db.scalar(
            select(DispatchOffer).where(
                DispatchOffer.order_id == order_id,
                DispatchOffer.status.in_(["PENDING", "ACCEPTED"]),
            ).with_for_update()
        )
        if active_offer:
            if active_offer.status == "PENDING" and _as_utc(active_offer.expires_at) <= now:
                active_offer.status = "EXPIRED"
                active_offer.responded_at = now
                db.flush()
            else:
                order.dispatch_retry_at = None
                return {"order_id": order_id, "result": "offer_already_active", "offer_id": active_offer.id}

        restaurant = db.get(Restaurant, order.restaurant_id)
        if not restaurant or not restaurant.is_active:
            return {"order_id": order_id, "result": "restaurant_unavailable"}

        already_tried = set(db.scalars(select(DispatchOffer.rider_id).where(DispatchOffer.order_id == order_id)).all())
        candidates = _nearby_rider_ids(order, restaurant)
        if not candidates:
            order.dispatch_retry_at = now + timedelta(seconds=10)
            order.updated_at = now
            db.commit()
            return {"order_id": order_id, "result": "no_online_riders"}

        scored_candidates: list[tuple[tuple[float, float, str], Rider, float, str | None, Order | None]] = []
        # Score all eligible candidates using distance, current occupancy, and
        # route-batch compatibility, while keeping all row locks and capacity rules.
        for rider_id, distance in candidates:
            if rider_id in already_tried:
                continue
            rider = db.scalar(select(Rider).where(Rider.id == rider_id).with_for_update())
            if not rider or not rider.is_available:
                continue
            active_count = db.scalar(
                select(func.count(DispatchOffer.id)).where(
                    DispatchOffer.rider_id == rider_id,
                    DispatchOffer.status.in_(["PENDING", "ACCEPTED"]),
                )
            ) or 0
            if active_count >= rider.capacity:
                continue

            batch_group_id = None
            matched_existing_order: Order | None = None
            if active_count > 0:
                accepted_offers = db.scalars(
                    select(DispatchOffer).where(
                        DispatchOffer.rider_id == rider_id,
                        DispatchOffer.status == "ACCEPTED",
                    )
                ).all()
                for accepted in accepted_offers:
                    existing_order = db.get(Order, accepted.order_id)
                    if existing_order and _is_batch_compatible(db, existing_order, order, restaurant):
                        batch_group_id = existing_order.batch_group_id or str(uuid4())
                        matched_existing_order = existing_order
                        break
                # Do not fill the second slot with an unrelated order while the
                # rider has an active delivery; this is a deliberate route-quality rule.
                if not batch_group_id:
                    continue

            score = _score_candidate(distance, active_count, is_batch_compatible=bool(batch_group_id))
            scored_candidates.append(((score, distance, rider.id), rider, distance, batch_group_id, matched_existing_order))

        if not scored_candidates:
            order.dispatch_retry_at = now + timedelta(seconds=10)
            order.updated_at = now
            db.commit()
            return {"order_id": order_id, "result": "no_capacity_or_compatible_rider"}

        scored_candidates.sort(key=lambda item: item[0])
        _, rider, distance, batch_group_id, matched_existing_order = scored_candidates[0]
        if batch_group_id and matched_existing_order:
            matched_existing_order.batch_group_id = batch_group_id
        order.dispatch_retry_at = None
        expires_at = now + timedelta(seconds=settings.offer_ttl_seconds)
        offer = DispatchOffer(
            order_id=order.id,
            rider_id=rider.id,
            status="PENDING",
            distance_km=distance,
            expires_at=expires_at,
        )
        if batch_group_id:
            order.batch_group_id = batch_group_id
        db.add(offer)
        db.commit()
        db.refresh(offer)

        # The database expiry is authoritative. This Redis ZSET is a fast timer;
        # the worker also sweeps PostgreSQL so a Redis restart cannot strand an offer.
        import json
        job = json.dumps({"kind": "expire_offer", "offer_id": offer.id, "order_id": order.id})
        try:
            get_redis().zadd(key("jobs:delayed"), {job: expires_at.timestamp()})
        except RedisError:
            pass

        publish_order_event(order.id, {"type": "dispatch.offer_created", "offer_id": offer.id, "rider_id": rider.id})
        return {"order_id": order.id, "result": "offered", "offer_id": offer.id, "rider_id": rider.id, "expires_at": expires_at.isoformat(), "distance_km": round(distance, 3), "batch_group_id": batch_group_id}


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def expire_offer(offer_id: str, order_id: str | None = None) -> dict:
    should_dispatch = False
    resolved_order_id = order_id
    with SessionLocal() as db:
        offer = db.scalar(select(DispatchOffer).where(DispatchOffer.id == offer_id).with_for_update())
        if not offer:
            return {"offer_id": offer_id, "result": "missing"}
        resolved_order_id = offer.order_id
        now = datetime.now(timezone.utc)
        if offer.status != "PENDING":
            return {"offer_id": offer_id, "result": "already_responded"}
        if _as_utc(offer.expires_at) > now:
            # A delayed message may arrive early because of clock/queue jitter.
            import json
            job = json.dumps({"kind": "expire_offer", "offer_id": offer.id, "order_id": offer.order_id})
            try:
                get_redis().zadd(key("jobs:delayed"), {job: _as_utc(offer.expires_at).timestamp()})
            except RedisError:
                pass
            return {"offer_id": offer_id, "result": "not_due"}
        offer.status = "EXPIRED"
        offer.responded_at = now
        should_dispatch = True
        db.commit()

    if should_dispatch and resolved_order_id:
        return {"offer_id": offer_id, "result": "expired", "next": dispatch_order(resolved_order_id)}
    return {"offer_id": offer_id, "result": "unchanged"}


def sweep_expired_offers(batch_size: int = 100) -> int:
    now = datetime.now(timezone.utc)
    with SessionLocal() as db:
        stale_ids = db.scalars(
            select(DispatchOffer.id).where(
                DispatchOffer.status == "PENDING",
                DispatchOffer.expires_at <= now,
            ).limit(batch_size)
        ).all()
    for offer_id in stale_ids:
        expire_offer(offer_id)
    return len(stale_ids)
