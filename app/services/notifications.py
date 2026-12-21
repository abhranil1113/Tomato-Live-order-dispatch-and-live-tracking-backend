import json
import logging

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.redis_client import get_redis, key
from app.models import Notification

logger = logging.getLogger("tomato-live-notifications")

EVENT_MESSAGES: dict[str, tuple[str, str]] = {
    "PAYMENT_SUCCEEDED": ("Payment Confirmed", "Your payment was successful. Your order is confirmed."),
    "ORDER_ACCEPTED": ("Order Accepted", "The restaurant has accepted your order."),
    "ORDER_READY": ("Order Ready", "Your food is ready. We are finding a delivery partner."),
    "RIDER_ASSIGNED": ("Rider Assigned", "A delivery partner has been assigned to your order."),
    "DELIVERY_PICKED_UP": ("Order Picked Up", "Your order has been picked up and is on its way."),
    "DELIVERY_IN_PROGRESS": ("Delivery In Progress", "Your delivery is in progress."),
    "ORDER_DELIVERED": ("Order Delivered", "Your order has been successfully delivered."),
    "ORDER_CANCELLED": ("Order Cancelled", "Your order has been cancelled."),
    "PAYMENT_REFUND_REQUIRED": ("Refund Required", "Your payment requires refund reconciliation. Support will review it."),
    "DELIVERY_DELAYED": ("Delivery Delayed", "Your delivery is taking longer than expected."),
}


def serialize_notification(n: Notification) -> dict:
    return {
        "id": n.id,
        "user_id": n.user_id,
        "order_id": n.order_id,
        "event_type": n.event_type,
        "title": n.title,
        "message": n.message,
        "payload": n.payload,
        "is_read": n.is_read,
        "created_at": n.created_at.isoformat() if n.created_at else None,
        "read_at": n.read_at.isoformat() if n.read_at else None,
    }


def publish_notification_event(user_id: str, notification_dict: dict) -> None:
    """Publish a user-scoped notification event to Redis Pub/Sub."""
    try:
        get_redis().publish(
            key(f"notifications:user:{user_id}"),
            json.dumps({"type": "notification.created", "data": notification_dict}, default=str),
        )
    except Exception:
        logger.debug("Redis Pub/Sub publish failed for user notification; SSE polling remains available")


def create_notification(
    db: Session,
    *,
    user_id: str,
    event_type: str,
    idempotency_key: str,
    order_id: str | None = None,
    title: str | None = None,
    message: str | None = None,
    payload: dict | None = None,
    publish: bool = True,
    commit: bool = True,
) -> tuple[Notification, bool]:
    """Persist a notification idempotently. Returns (notification, created).

    When commit=False, uses a savepoint + flush so the caller retains control
    of the outer transaction (e.g., transactional outbox relay).
    """
    existing = db.scalar(select(Notification).where(Notification.idempotency_key == idempotency_key))
    if existing:
        return existing, False

    default_title, default_message = EVENT_MESSAGES.get(event_type, (event_type, event_type))
    notification = Notification(
        user_id=user_id,
        order_id=order_id,
        event_type=event_type,
        title=title or default_title,
        message=message or default_message,
        payload=payload or {},
        is_read=False,
        idempotency_key=idempotency_key,
    )
    if not commit:
        try:
            with db.begin_nested():
                db.add(notification)
                db.flush()
            return notification, True
        except IntegrityError:
            existing = db.scalar(select(Notification).where(Notification.idempotency_key == idempotency_key))
            if existing:
                return existing, False
            raise

    db.add(notification)
    try:
        db.commit()
        db.refresh(notification)
    except IntegrityError:
        db.rollback()
        existing = db.scalar(select(Notification).where(Notification.idempotency_key == idempotency_key))
        if existing:
            return existing, False
        raise

    if publish:
        publish_notification_event(user_id, serialize_notification(notification))
    return notification, True
