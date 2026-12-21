from datetime import datetime, timezone

from sqlalchemy.orm import Session

from app.core.redis_client import get_redis, key
from app.models import Order, Restaurant
from app.services.common import haversine_km
from app.services.locations import get_rider_location


def build_order_snapshot(db: Session, order: Order) -> dict:
    restaurant = db.get(Restaurant, order.restaurant_id)
    rider_location = get_rider_location(order.assigned_rider_id) if order.assigned_rider_id else None
    eta = order.expected_delivery_at
    eta_minutes = None
    distance_km = None
    if rider_location:
        distance_km = haversine_km(rider_location["lat"], rider_location["lng"], order.delivery_lat, order.delivery_lng)
        # Conservative urban estimate: 20 km/h plus a 4-minute handoff buffer.
        eta_minutes = max(1, round((distance_km / 20.0) * 60 + 4))
        eta = datetime.now(timezone.utc).replace(microsecond=0)
        from datetime import timedelta
        eta = eta + timedelta(minutes=eta_minutes)
    result = {
        "id": order.id,
        "status": order.status,
        "payment_status": order.payment_status,
        "total": round(order.total_paise / 100, 2),
        "total_paise": order.total_paise,
        "surge_multiplier": order.surge_multiplier,
        "restaurant": {"id": restaurant.id, "name": restaurant.name, "lat": restaurant.lat, "lng": restaurant.lng} if restaurant else None,
        "rider_id": order.assigned_rider_id,
        "rider_location": rider_location,
        "delivery_location": {"lat": order.delivery_lat, "lng": order.delivery_lng},
        "eta": eta.isoformat() if eta else None,
        "eta_minutes": eta_minutes,
        "expected_delivery_at": order.expected_delivery_at.isoformat(),
        "batch_group_id": order.batch_group_id,
    }
    return result


def publish_order_event(order_id: str, event: dict) -> None:
    try:
        get_redis().publish(key(f"tracking:order:{order_id}"), __import__("json").dumps(event, default=str))
    except Exception:
        # Tracking is also polled by SSE, so a transient pub/sub failure does not
        # affect the order transaction or the canonical PostgreSQL state.
        return
