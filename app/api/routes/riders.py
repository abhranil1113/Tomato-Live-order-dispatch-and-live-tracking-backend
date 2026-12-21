import logging
from datetime import datetime, timezone

logger = logging.getLogger("tomato-live-riders")

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.api.deps import get_current_user
from app.core.database import get_db
from app.models import DispatchOffer, Order, Rider, User
from app.schemas import LocationIn
from app.services.common import as_utc, enqueue_outbox
from app.services.locations import ingest_rider_location
from app.services.tracking import publish_order_event

router = APIRouter(prefix="/riders", tags=["Riders"])


def _check_rider_access(rider_id: str, user: User, db: Session) -> Rider:
    if user.role != "admin" and (user.role != "rider" or user.id != rider_id):
        raise HTTPException(status_code=403, detail="You can only access your own rider account")
    rider = db.get(Rider, rider_id)
    if not rider:
        raise HTTPException(status_code=404, detail="Rider not found")
    return rider


@router.post("/{rider_id}/location")
def update_location(rider_id: str, payload: LocationIn, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    _check_rider_access(rider_id, user, db)
    result = ingest_rider_location(db, rider_id, payload.lat, payload.lng, payload.heading, payload.speed_kmh)
    return {"message": "Location recorded", **result}


@router.get("/{rider_id}/offers")
def list_offers(rider_id: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    _check_rider_access(rider_id, user, db)
    offers = db.scalars(
        select(DispatchOffer)
        .where(DispatchOffer.rider_id == rider_id)
        .order_by(DispatchOffer.created_at.desc())
        .limit(100)
    ).all()
    return {"offers": [{"offer_id": offer.id, "order_id": offer.order_id} for offer in offers]}


@router.post("/{rider_id}/offers/{offer_id}/accept")
def accept_offer(rider_id: str, offer_id: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    _check_rider_access(rider_id, user, db)

    offer_ref = db.get(DispatchOffer, offer_id)
    if not offer_ref or offer_ref.rider_id != rider_id:
        raise HTTPException(status_code=404, detail="Offer not found for this rider")
    # Lock in a consistent order: Order -> Offer -> Rider. Dispatch uses the
    # same order, preventing an offer-accept/dispatch lock-order deadlock.
    order = db.scalar(select(Order).where(Order.id == offer_ref.order_id).with_for_update())
    offer = db.scalar(select(DispatchOffer).where(DispatchOffer.id == offer_id).with_for_update())
    rider = db.scalar(select(Rider).where(Rider.id == rider_id).with_for_update())
    if not offer or offer.rider_id != rider_id:
        raise HTTPException(status_code=404, detail="Offer not found for this rider")
    if not order or not rider:
        raise HTTPException(status_code=404, detail="Order or rider not found")

    now = datetime.now(timezone.utc)
    if offer.status == "PENDING" and as_utc(offer.expires_at) <= now:
        offer.status = "EXPIRED"
        offer.responded_at = now
        if order.status == "READY" and not order.assigned_rider_id:
            enqueue_outbox(db, "dispatch_order", {"order_id": order.id})
        db.commit()
        raise HTTPException(status_code=409, detail="Offer has expired; the order will be offered to the next rider")
    if offer.status != "PENDING":
        raise HTTPException(status_code=409, detail=f"Offer is already {offer.status.lower()}")
    if order.status != "READY" or order.assigned_rider_id:
        raise HTTPException(status_code=409, detail="Order is no longer available for assignment")

    active_count = db.scalar(
        select(func.count(DispatchOffer.id)).where(
            DispatchOffer.rider_id == rider_id,
            DispatchOffer.status.in_(["PENDING", "ACCEPTED"]),
        )
    ) or 0
    if active_count > rider.capacity:
        raise HTTPException(status_code=409, detail="Rider capacity is already full")

    # The offer itself reserved a capacity slot while PENDING. A lock on the
    # rider row serializes simultaneous accept attempts for this rider.
    offer.status = "ACCEPTED"
    offer.responded_at = now
    order.assigned_rider_id = rider_id
    order.assigned_at = now
    db.commit()
    publish_order_event(order.id, {
        "type": "dispatch.offer_accepted",
        "order_id": order.id,
        "rider_id": rider_id,
        "offer_id": offer.id,
        "at": now.isoformat(),
    })
    try:
        from app.services.notifications import create_notification
        from app.services.scheduler import schedule_rider_reminders

        create_notification(
            db, user_id=order.customer_id, order_id=order.id,
            event_type="RIDER_ASSIGNED",
            idempotency_key=f"notif:rider_assigned:customer:{order.id}:{offer.id}",
            payload={"rider_id": rider_id, "offer_id": offer.id},
        )
        create_notification(
            db, user_id=rider_id, order_id=order.id,
            event_type="RIDER_ASSIGNED",
            title="New Delivery Assignment",
            message="You have received a new delivery assignment.",
            idempotency_key=f"notif:rider_assigned:rider:{order.id}:{offer.id}",
            payload={"order_id": order.id, "offer_id": offer.id},
        )
        schedule_rider_reminders(
            db, order_id=order.id, customer_id=order.customer_id, rider_id=rider_id, assigned_at=now,
        )
    except Exception:
        logger.exception("Notification/reminder scheduling failed for order=%s offer=%s rider=%s", order.id, offer.id, rider_id)
    return {"message": "Offer accepted", "offer_id": offer.id, "order_id": order.id, "rider_id": rider_id, "order_status": order.status}
