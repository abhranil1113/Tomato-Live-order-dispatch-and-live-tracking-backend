from datetime import datetime, timezone
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.core.config import settings
from app.main import app
from app.models import Base, Notification, Order, Restaurant, Rider, ScheduledJob, ScheduledJobStatus, User
from app.services.notifications import create_notification
from app.services.scheduler import _execute_job, cancel_order_reminders, schedule_rider_reminders


def _make_sqlite_session():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)


def _seed_order(db, status="READY", assigned_rider_id="rider-1"):
    now = datetime.now(timezone.utc)
    db.add(User(id="cust-1", email="cust1@example.com", full_name="Cust", password_hash="x", role="customer"))
    db.add(User(id="rest-1", email="rest1@example.com", full_name="Rest", password_hash="x", role="restaurant"))
    db.add(Restaurant(id="rest-1", name="Test Kitchen", lat=22.57, lng=88.36))
    db.add(User(id="rider-1", email="rider1@example.com", full_name="Rider", password_hash="x", role="rider"))
    db.add(Rider(id="rider-1", capacity=2, is_available=True))
    db.flush()
    order = Order(
        id="order-1",
        customer_id="cust-1",
        restaurant_id="rest-1",
        idempotency_key="k1",
        request_hash="a" * 64,
        items=[{"name": "Burger", "quantity": 1, "unit_price_paise": 1000}],
        status=status,
        payment_status="SUCCEEDED",
        subtotal_paise=1000,
        delivery_fee_paise=300,
        surge_multiplier=1.0,
        total_paise=1300,
        delivery_lat=22.57,
        delivery_lng=88.36,
        assigned_rider_id=assigned_rider_id,
        assigned_at=now,
        expected_delivery_at=now,
    )
    db.add(order)
    db.commit()
    return order


def test_create_notification_is_idempotent():
    factory = _make_sqlite_session()
    with factory() as db:
        _seed_order(db)
        with patch("app.services.notifications.publish_notification_event"):
            n1, created1 = create_notification(
                db, user_id="cust-1", event_type="PAYMENT_SUCCEEDED", order_id="order-1", idempotency_key="pay:evt-1"
            )
            n2, created2 = create_notification(
                db, user_id="cust-1", event_type="PAYMENT_SUCCEEDED", order_id="order-1", idempotency_key="pay:evt-1"
            )
        assert created1 is True
        assert created2 is False
        assert n1.id == n2.id
        assert len(db.scalars(select(Notification)).all()) == 1


def test_schedule_rider_reminders_creates_four_unique_jobs():
    factory = _make_sqlite_session()
    assigned_at = datetime(2026, 12, 21, 10, 0, 0, tzinfo=timezone.utc)
    with factory() as db:
        _seed_order(db)
        first = schedule_rider_reminders(db, order_id="order-1", customer_id="cust-1", rider_id="rider-1", assigned_at=assigned_at)
        second = schedule_rider_reminders(db, order_id="order-1", customer_id="cust-1", rider_id="rider-1", assigned_at=assigned_at)
        assert len(first) == len(settings.reminder_minute_offsets)
        assert len(second) == 0
        all_jobs = db.scalars(select(ScheduledJob)).all()
        assert len(all_jobs) == 4


def test_cancel_order_reminders_marks_pending_cancelled():
    factory = _make_sqlite_session()
    assigned_at = datetime(2026, 12, 21, 10, 0, 0, tzinfo=timezone.utc)
    with factory() as db:
        _seed_order(db)
        schedule_rider_reminders(db, order_id="order-1", customer_id="cust-1", rider_id="rider-1", assigned_at=assigned_at)
        cancelled = cancel_order_reminders(db, "order-1")
        assert cancelled == 4
        statuses = {j.status for j in db.scalars(select(ScheduledJob)).all()}
        assert statuses == {ScheduledJobStatus.CANCELLED.value}


def test_reminder_skipped_for_delivered_or_reassigned_order():
    factory = _make_sqlite_session()
    assigned_at = datetime(2026, 12, 21, 10, 0, 0, tzinfo=timezone.utc)
    with factory() as db:
        order = _seed_order(db, status="DELIVERED", assigned_rider_id="rider-1")
        jobs = schedule_rider_reminders(db, order_id=order.id, customer_id="cust-1", rider_id="rider-1", assigned_at=assigned_at)
        assert _execute_job(db, jobs[0]) == "SKIPPED_TERMINAL"

        order.status = "PICKED_UP"
        order.assigned_rider_id = "rider-2"
        db.commit()
        assert _execute_job(db, jobs[1]) == "SKIPPED_REASSIGNED"


def test_openapi_includes_notification_and_job_endpoints():
    client = TestClient(app)
    paths = client.get("/openapi.json").json()["paths"]
    for expected in (
        "/api/notifications",
        "/api/notifications/unread-count",
        "/api/notifications/stream",
        "/api/notifications/read-all",
        "/api/notifications/{notification_id}",
        "/api/notifications/{notification_id}/read",
        "/api/admin/notifications/stats",
        "/api/admin/jobs",
        "/api/admin/jobs/stats",
        "/api/admin/jobs/{job_id}",
        "/api/admin/jobs/{job_id}/retry",
    ):
        assert expected in paths, f"Missing OpenAPI path: {expected}"
