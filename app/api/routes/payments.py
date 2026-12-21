import hashlib
import json
import logging
from datetime import datetime, timezone

logger = logging.getLogger("tomato-live-payments")

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api.deps import get_current_user
from app.core.config import settings
from app.core.database import get_db
from app.models import Order, Payment, PaymentWebhookEvent, User
from app.schemas import RazorpayOrderIn
from app.services.payments import verify_eval_webhook_signature, verify_razorpay_webhook_signature
from app.services.tracking import publish_order_event

router = APIRouter(prefix="/payments", tags=["Payments"])


@router.post("/webhook")
async def mock_payment_webhook(request: Request, x_signature: str | None = Header(default=None, alias="X-Signature"), db: Session = Depends(get_db)):
    if not x_signature:
        raise HTTPException(status_code=400, detail="X-Signature header is required")
    raw_body = await request.body()
    _, payload_hash = verify_eval_webhook_signature(raw_body, x_signature)
    try:
        payload = json.loads(raw_body)
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=400, detail="Webhook body must be valid JSON") from exc

    event_id = str(payload.get("id", "")).strip()
    event_type = payload.get("type")
    data = payload.get("data") or {}
    order_id = str(data.get("order_id", "")).strip()
    if not event_id or not order_id:
        raise HTTPException(status_code=400, detail="Webhook requires id and data.order_id")
    if event_type != "payment.succeeded":
        raise HTTPException(status_code=400, detail="Unsupported payment event type")
    if db.get(PaymentWebhookEvent, event_id):
        raise HTTPException(status_code=409, detail="Webhook event has already been processed")

    order = db.scalar(select(Order).where(Order.id == order_id).with_for_update())
    payment = db.scalar(select(Payment).where(Payment.order_id == order_id).with_for_update())
    if not order or not payment:
        raise HTTPException(status_code=404, detail="Order payment record not found")
    try:
        amount = int(data.get("amount"))
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail="data.amount must be an integer amount in paise") from exc
    if amount != order.total_paise:
        raise HTTPException(status_code=409, detail="Webhook amount does not match the order total")

    db.add(PaymentWebhookEvent(id=event_id, event_type=event_type, order_id=order_id, payload_sha256=payload_hash))
    now = datetime.now(timezone.utc)
    if order.status == "CANCELLED":
        payment.status = "REFUND_REQUIRED"
        payment.provider = "mock"
        payment.provider_payment_id = event_id
        payment.updated_at = now
        order.payment_status = "REFUND_REQUIRED"
        order.updated_at = now
        try:
            db.commit()
        except IntegrityError as exc:
            db.rollback()
            raise HTTPException(status_code=409, detail="Webhook event has already been processed") from exc
        publish_order_event(order.id, {"type": "payment.refund_required", "order_id": order.id})
        try:
            from app.services.notifications import create_notification
            create_notification(
                db, user_id=order.customer_id, order_id=order.id,
                event_type="PAYMENT_REFUND_REQUIRED",
                idempotency_key=f"notif:refund:{order.id}:{event_id}",
                payload={"event_id": event_id},
            )
        except Exception:
            logger.exception("Notification failed for refund-required order=%s event=%s", order.id, event_id)
        return {
            "received": True,
            "event_id": event_id,
            "payment_status": "REFUND_REQUIRED",
            "order_status": order.status,
            "reconciliation": "refund_required",
        }

    payment.status = "SUCCEEDED"
    payment.provider = "mock"
    payment.provider_payment_id = event_id
    payment.updated_at = now
    order.payment_status = "SUCCEEDED"
    order.updated_at = now
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail="Webhook event has already been processed") from exc
    publish_order_event(order.id, {"type": "payment.succeeded", "order_id": order.id})
    try:
        from app.services.notifications import create_notification
        create_notification(
            db, user_id=order.customer_id, order_id=order.id,
            event_type="PAYMENT_SUCCEEDED",
            idempotency_key=f"notif:paid:{order.id}:{event_id}",
            payload={"event_id": event_id},
        )
    except Exception:
        logger.exception("Notification failed for payment succeeded order=%s event=%s", order.id, event_id)
    return {"received": True, "event_id": event_id, "payment_status": "SUCCEEDED", "order_status": order.status}


@router.post("/razorpay/order")
async def create_razorpay_order(payload: RazorpayOrderIn, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    order = db.get(Order, payload.order_id)
    if not order or order.customer_id != user.id:
        raise HTTPException(status_code=404, detail="Order not found")
    if order.status == "CANCELLED":
        raise HTTPException(status_code=409, detail="Cannot create payment for a cancelled order")
    if not settings.razorpay_key_id or not settings.razorpay_key_secret:
        raise HTTPException(status_code=503, detail="Razorpay credentials are not configured")
    payment = db.scalar(select(Payment).where(Payment.order_id == order.id))
    if not payment:
        raise HTTPException(status_code=404, detail="Payment record not found")
    if payment.status == "SUCCEEDED":
        raise HTTPException(status_code=409, detail="Order is already paid")
    if payment.provider_order_id and payment.status == "CREATED":
        return {
            "key_id": settings.razorpay_key_id,
            "razorpay_order_id": payment.provider_order_id,
            "amount": order.total_paise,
            "currency": "INR",
            "internal_order_id": order.id,
        }
    total_paise = order.total_paise
    order_id = order.id
    # Release DB transaction before external HTTP call so no row lock is held over the network.
    db.rollback()

    async with httpx.AsyncClient(timeout=15) as client:
        response = await client.post(
            f"{settings.razorpay_base_url.rstrip('/')}/orders",
            auth=(settings.razorpay_key_id, settings.razorpay_key_secret),
            json={"amount": total_paise, "currency": "INR", "receipt": order_id},
        )
    if response.status_code >= 400:
        raise HTTPException(status_code=502, detail="Razorpay could not create an order")
    provider_order = response.json()

    order = db.scalar(select(Order).where(Order.id == order_id).with_for_update())
    payment = db.scalar(select(Payment).where(Payment.order_id == order_id).with_for_update())
    if not order or not payment:
        raise HTTPException(status_code=404, detail="Order or payment record not found")
    if order.status == "CANCELLED":
        raise HTTPException(status_code=409, detail="Order was cancelled during payment creation")
    if payment.status == "SUCCEEDED":
        raise HTTPException(status_code=409, detail="Order is already paid")
    payment.provider = "razorpay"
    payment.provider_order_id = provider_order["id"]
    payment.status = "CREATED"
    payment.updated_at = datetime.now(timezone.utc)
    db.commit()
    return {
        "key_id": settings.razorpay_key_id,
        "razorpay_order_id": provider_order["id"],
        "amount": order.total_paise,
        "currency": "INR",
        "internal_order_id": order.id,
    }


@router.post("/razorpay/webhook")
async def razorpay_webhook(request: Request, x_razorpay_signature: str | None = Header(default=None, alias="X-Razorpay-Signature"), db: Session = Depends(get_db)):
    if not x_razorpay_signature or not verify_razorpay_webhook_signature(await request.body(), x_razorpay_signature):
        raise HTTPException(status_code=401, detail="Invalid Razorpay webhook signature")
    try:
        payload = await request.json()
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Invalid webhook JSON") from exc
    event_id = str(payload.get("id", ""))
    event_type = payload.get("event")
    if not event_id or db.get(PaymentWebhookEvent, event_id):
        raise HTTPException(status_code=409, detail="Missing or replayed Razorpay event")
    if event_type != "payment.captured":
        return {"received": True, "ignored": True}
    entity = (((payload.get("payload") or {}).get("payment") or {}).get("entity") or {})
    provider_order_id = entity.get("order_id")
    payment = db.scalar(select(Payment).where(Payment.provider_order_id == provider_order_id).with_for_update())
    if not payment:
        raise HTTPException(status_code=404, detail="Razorpay order is not mapped")
    order = db.scalar(select(Order).where(Order.id == payment.order_id).with_for_update())
    if int(entity.get("amount", -1)) != order.total_paise:
        raise HTTPException(status_code=409, detail="Razorpay amount mismatch")
    db.add(PaymentWebhookEvent(id=event_id, event_type=event_type, order_id=order.id, payload_sha256=hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()))
    now = datetime.now(timezone.utc)
    if order.status == "CANCELLED":
        payment.status = "REFUND_REQUIRED"
        payment.provider_payment_id = entity.get("id")
        payment.updated_at = now
        order.payment_status = "REFUND_REQUIRED"
        order.updated_at = now
        db.commit()
        publish_order_event(order.id, {"type": "payment.refund_required", "order_id": order.id})
        try:
            from app.services.notifications import create_notification
            create_notification(
                db, user_id=order.customer_id, order_id=order.id,
                event_type="PAYMENT_REFUND_REQUIRED",
                idempotency_key=f"notif:refund:{order.id}:{event_id}",
                payload={"event_id": event_id},
            )
        except Exception:
            logger.exception("Notification failed for Razorpay refund-required order=%s event=%s", order.id, event_id)
        return {"received": True, "order_id": order.id, "payment_status": "REFUND_REQUIRED", "reconciliation": "refund_required"}
    payment.status = "SUCCEEDED"
    payment.provider_payment_id = entity.get("id")
    payment.updated_at = now
    order.payment_status = "SUCCEEDED"
    order.updated_at = now
    db.commit()
    publish_order_event(order.id, {"type": "payment.succeeded", "order_id": order.id})
    try:
        from app.services.notifications import create_notification
        create_notification(
            db, user_id=order.customer_id, order_id=order.id,
            event_type="PAYMENT_SUCCEEDED",
            idempotency_key=f"notif:paid:{order.id}:{event_id}",
            payload={"event_id": event_id},
        )
    except Exception:
        logger.exception("Notification failed for Razorpay payment succeeded order=%s event=%s", order.id, event_id)
    return {"received": True, "order_id": order.id, "payment_status": "SUCCEEDED"}
