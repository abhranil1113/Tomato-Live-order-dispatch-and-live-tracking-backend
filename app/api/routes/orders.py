import hashlib
import json
import logging
import math
import time

logger = logging.getLogger("tomato-live-orders")
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, status
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api.deps import get_current_user
from app.core.config import settings
from app.core.database import SessionLocal, get_db
from app.core.security import create_tracking_token, decode_token
from app.models import DispatchOffer, Order, OrderStatusHistory, Payment, Restaurant, User
from app.schemas import OrderCreateIn, OrderStatusIn
from app.services.common import enqueue_outbox, stable_hash
from app.services.order_state import can_transition
from app.services.surge import calculate_surge_multiplier
from app.services.tracking import build_order_snapshot, publish_order_event

router = APIRouter(prefix="/orders", tags=["Orders"])


def _authorize_order(order: Order, user: User) -> None:
    if user.role == "admin":
        return
    if user.role == "customer" and order.customer_id == user.id:
        return
    if user.role == "restaurant" and order.restaurant_id == user.id:
        return
    if user.role == "rider" and order.assigned_rider_id == user.id:
        return
    raise HTTPException(status_code=403, detail="You do not have access to this order")


@router.post("", status_code=status.HTTP_201_CREATED)
def create_order(
    payload: OrderCreateIn,
    request: Request,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if user.role != "customer":
        raise HTTPException(status_code=403, detail="Only customers can create orders")
    if not idempotency_key or not idempotency_key.strip() or len(idempotency_key) > 128:
        raise HTTPException(status_code=400, detail="A valid Idempotency-Key header is required")

    request_data = payload.model_dump(mode="json")
    request_hash = stable_hash(request_data)
    existing = db.scalar(
        select(Order).where(Order.customer_id == user.id, Order.idempotency_key == idempotency_key)
    )
    if existing:
        if existing.request_hash != request_hash:
            raise HTTPException(status_code=409, detail="Idempotency-Key was already used with a different request body")
        return build_order_snapshot(db, existing)

    restaurant = db.get(Restaurant, payload.restaurant_id)
    if not restaurant or not restaurant.is_active:
        raise HTTPException(status_code=404, detail="Restaurant was not found or is inactive")

    subtotal = payload.subtotal_paise
    multiplier = calculate_surge_multiplier(db, restaurant.id, restaurant.lat, restaurant.lng)
    base_fee = payload.delivery_fee_paise if payload.delivery_fee_paise is not None else settings.base_delivery_fee_paise
    surge_fee = int(math.ceil(base_fee * multiplier))
    now = datetime.now(timezone.utc)
    order = Order(
        customer_id=user.id,
        restaurant_id=restaurant.id,
        idempotency_key=idempotency_key,
        request_hash=request_hash,
        items=[item.model_dump() for item in payload.items],
        status="PLACED",
        payment_status="PENDING",
        subtotal_paise=subtotal,
        delivery_fee_paise=surge_fee,
        surge_multiplier=multiplier,
        total_paise=subtotal + surge_fee,
        delivery_lat=payload.delivery_lat,
        delivery_lng=payload.delivery_lng,
        customer_note=payload.customer_note,
        expected_delivery_at=now + timedelta(minutes=45),
        placed_at=now,
    )
    db.add(order)
    db.flush()
    db.add(Payment(order_id=order.id, amount_paise=order.total_paise, provider="mock", status="PENDING"))
    db.add(OrderStatusHistory(order_id=order.id, from_status=None, to_status="PLACED", actor_id=user.id))
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        existing = db.scalar(
            select(Order).where(Order.customer_id == user.id, Order.idempotency_key == idempotency_key)
        )
        if existing and existing.request_hash == request_hash:
            return build_order_snapshot(db, existing)
        raise HTTPException(status_code=409, detail="Idempotency-Key conflict")
    db.refresh(order)
    publish_order_event(order.id, {"type": "order.created", "status": order.status})
    return build_order_snapshot(db, order)


@router.get("/{order_id}")
def get_order(order_id: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    order = db.get(Order, order_id)
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    _authorize_order(order, user)
    return build_order_snapshot(db, order)


@router.post("/{order_id}/status")
def update_order_status(
    order_id: str,
    payload: OrderStatusIn,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    order = db.scalar(select(Order).where(Order.id == order_id).with_for_update())
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    target = payload.status
    if not can_transition(order.status, target):
        raise HTTPException(status_code=409, detail=f"Illegal order transition: {order.status} -> {target}")

    if target in {"ACCEPTED", "READY"}:
        if user.role != "admin" and (user.role != "restaurant" or user.id != order.restaurant_id):
            raise HTTPException(status_code=403, detail="Only the owning restaurant can update this status")
        if order.payment_status != "SUCCEEDED":
            raise HTTPException(status_code=409, detail="Order cannot be accepted before successful payment")
        if target == "READY" and order.status != "ACCEPTED":
            raise HTTPException(status_code=409, detail="Restaurant must accept the order before marking it READY")
    elif target in {"PICKED_UP", "DELIVERED"}:
        if user.role != "admin" and (user.role != "rider" or order.assigned_rider_id != user.id):
            raise HTTPException(status_code=403, detail="Only the assigned rider can update this status")
        if not order.assigned_rider_id:
            raise HTTPException(status_code=409, detail="No rider has accepted this order")
    elif target == "CANCELLED":
        owner_or_restaurant = (user.role == "customer" and order.customer_id == user.id) or (user.role == "restaurant" and order.restaurant_id == user.id)
        if user.role != "admin" and not owner_or_restaurant:
            raise HTTPException(status_code=403, detail="You cannot cancel this order")
        if order.assigned_rider_id:
            raise HTTPException(status_code=409, detail="An order with an assigned rider cannot be cancelled through this endpoint")

    old_status = order.status
    now = datetime.now(timezone.utc)
    order.status = target
    order.updated_at = now
    if target == "ACCEPTED":
        order.accepted_at = now
    elif target == "READY":
        order.ready_at = now
        enqueue_outbox(db, "dispatch_order", {"order_id": order.id})
    elif target == "PICKED_UP":
        order.picked_up_at = now
    elif target == "DELIVERED":
        order.delivered_at = now
        active_offer = db.scalar(
            select(DispatchOffer).where(
                DispatchOffer.order_id == order.id,
                DispatchOffer.rider_id == order.assigned_rider_id,
                DispatchOffer.status == "ACCEPTED",
            ).with_for_update()
        )
        if active_offer:
            active_offer.status = "COMPLETED"
            active_offer.responded_at = now
    elif target == "CANCELLED":
        order.cancelled_at = now
        pending = db.scalars(
            select(DispatchOffer).where(DispatchOffer.order_id == order.id, DispatchOffer.status == "PENDING")
        ).all()
        for offer in pending:
            offer.status = "CANCELLED"
            offer.responded_at = now

    db.add(OrderStatusHistory(order_id=order.id, from_status=old_status, to_status=target, actor_id=user.id))
    _event_map = {
        "ACCEPTED": "ORDER_ACCEPTED",
        "READY": "ORDER_READY",
        "PICKED_UP": "DELIVERY_PICKED_UP",
        "DELIVERED": "ORDER_DELIVERED",
        "CANCELLED": "ORDER_CANCELLED",
    }
    if target in _event_map:
        enqueue_outbox(db, "notification", {
            "user_id": order.customer_id,
            "order_id": order.id,
            "event_type": _event_map[target],
            "idempotency_key": f"notif:status:{order.id}:{target}",
            "payload": {"from": old_status, "status": target},
        })
    db.commit()
    db.refresh(order)
    if target in {"DELIVERED", "CANCELLED"} and order.assigned_rider_id:
        from app.services.locations import invalidate_rider_active_orders_cache
        invalidate_rider_active_orders_cache(order.assigned_rider_id)
    event = {"type": "order.status", "order_id": order.id, "from": old_status, "status": target, "at": now.isoformat()}
    publish_order_event(order.id, event)
    if target in {"DELIVERED", "CANCELLED"}:
        try:
            from app.services.scheduler import cancel_order_reminders
            cancel_order_reminders(db, order.id)
        except Exception:
            logger.exception("Reminder cancellation failed for order=%s status=%s", order.id, target)
    return build_order_snapshot(db, order)


@router.post("/{order_id}/tracking-token")
def issue_tracking_token(order_id: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    order = db.get(Order, order_id)
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    _authorize_order(order, user)
    if user.role != "customer":
        raise HTTPException(status_code=403, detail="Only the customer can create a tracking token")
    return {"tracking_token": create_tracking_token(order.id, user.id), "expires_in": 300}


@router.get("/{order_id}/track")
def track_order(order_id: str, token: str = Query(..., min_length=20), last_event_id: str | None = Header(default=None, alias="Last-Event-ID")):
    claims = decode_token(token, expected_type="tracking")
    if claims.get("order_id") != order_id or claims.get("scope") != "order:track":
        raise HTTPException(status_code=403, detail="Tracking token is not valid for this order")
    with SessionLocal() as db:
        order = db.get(Order, order_id)
        if not order or (order.customer_id != claims.get("sub") and claims.get("role") != "admin"):
            raise HTTPException(status_code=404, detail="Order not found")

    def event_stream():
        from app.core.redis_client import get_redis, key as redis_key

        previous = None
        sequence = int(last_event_id) if last_event_id and last_event_id.isdigit() else 0
        pubsub = None
        try:
            pubsub = get_redis().pubsub(ignore_subscribe_messages=True)
            pubsub.subscribe(redis_key(f"tracking:order:{order_id}"))
        except Exception:
            pubsub = None

        try:
            # Vercel functions have a finite request duration. Clients reconnect with
            # a fresh short-lived tracking token; Last-Event-ID is accepted for clients.
            for _ in range(25):
                with SessionLocal() as db:
                    order = db.get(Order, order_id)
                    if not order:
                        yield "event: error\ndata: {\"message\":\"Order not found\"}\n\n"
                        return
                    snapshot = build_order_snapshot(db, order)
                encoded = json.dumps(snapshot, separators=(",", ":"), default=str)
                if encoded != previous:
                    sequence += 1
                    yield f"id: {sequence}\nevent: order.update\ndata: {encoded}\n\n"
                    previous = encoded
                else:
                    yield ": keep-alive\n\n"
                if order.status in {"DELIVERED", "CANCELLED"}:
                    return
                if pubsub is not None:
                    try:
                        # Wake immediately on Redis Pub/Sub events; fall back to 2s snapshot refresh.
                        pubsub.get_message(timeout=2.0)
                    except Exception:
                        time.sleep(2)
                else:
                    time.sleep(2)
        finally:
            if pubsub is not None:
                try:
                    pubsub.unsubscribe(redis_key(f"tracking:order:{order_id}"))
                    pubsub.close()
                except Exception:
                    pass

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no", "Connection": "keep-alive"},
    )
