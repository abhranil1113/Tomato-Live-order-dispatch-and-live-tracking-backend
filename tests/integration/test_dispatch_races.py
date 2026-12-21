"""PostgreSQL concurrency tests for the dispatch invariants.

Run with TEST_DATABASE_URL pointing to a disposable PostgreSQL database:
  TEST_DATABASE_URL=postgresql+psycopg://... pytest -m integration
"""

import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker

from app.models import Base, DispatchOffer, Order, Payment, Restaurant, Rider, User

pytestmark = pytest.mark.integration

_FORBIDDEN_DB_SUBSTRINGS = ("prod", "production", "staging", "live")


def _validate_disposable_test_db_url(url: str) -> None:
    """Refuse to run destructive create_all/drop_all unless the URL is clearly a disposable test DB."""
    app_db_url = os.getenv("DATABASE_URL")
    if app_db_url and url.strip() == app_db_url.strip():
        raise RuntimeError(
            "Safety guard: TEST_DATABASE_URL matches DATABASE_URL. "
            "Use a separate disposable test database; never run destructive race tests on your app DB."
        )
    parsed = urlparse(url)
    db_name = (parsed.path or "").lstrip("/").lower()
    if not db_name or "test" not in db_name:
        raise RuntimeError(
            f"Safety guard: database name '{db_name}' in TEST_DATABASE_URL must contain 'test' "
            "(e.g. tomato_live_test) before running Base.metadata.drop_all()."
        )
    for forbidden in _FORBIDDEN_DB_SUBSTRINGS:
        if forbidden in db_name and f"{forbidden}_test" not in db_name and "test" not in db_name.replace(forbidden, ""):
            raise RuntimeError(
                f"Safety guard: refusing to run destructive tests against database '{db_name}' "
                f"(matches forbidden substring '{forbidden}')."
            )


@pytest.fixture(scope="module")
def test_session_factory():
    url = os.getenv("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL is not set")
    _validate_disposable_test_db_url(url)
    engine = create_engine(url, pool_size=20, max_overflow=20, pool_pre_ping=True)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    from app.services import dispatch
    original_session_local = dispatch.SessionLocal
    original_candidates = dispatch._nearby_rider_ids
    dispatch.SessionLocal = factory
    dispatch._nearby_rider_ids = lambda order, restaurant: [(CURRENT_RIDER_ID, 0.2)]
    yield factory
    dispatch.SessionLocal = original_session_local
    dispatch._nearby_rider_ids = original_candidates
    Base.metadata.drop_all(engine)
    engine.dispose()


CURRENT_RIDER_ID = ""


def _seed(factory, rider_capacity=2, order_count=1):
    global CURRENT_RIDER_ID
    with factory() as db:
        suffix = datetime.now(timezone.utc).strftime("%H%M%S%f")
        customer_id = f"race-customer-{suffix}"
        restaurant_id = f"race-restaurant-{suffix}"
        db.add(User(id=customer_id, email=f"{customer_id}@example.test", full_name="Race customer", password_hash="unused", role="customer"))
        db.add(User(id=restaurant_id, email=f"{restaurant_id}@example.test", full_name="Race restaurant", password_hash="unused", role="restaurant"))
        db.add(Restaurant(id=restaurant_id, name="Race kitchen", lat=22.57, lng=88.36))
        CURRENT_RIDER_ID = f"race-rider-{suffix}"
        db.add(User(id=CURRENT_RIDER_ID, email=f"{CURRENT_RIDER_ID}@example.test", full_name="Race rider", password_hash="unused", role="rider"))
        db.add(Rider(id=CURRENT_RIDER_ID, capacity=rider_capacity, is_available=True, last_lat=22.57, last_lng=88.36, last_location_at=datetime.now(timezone.utc)))
        db.flush()
        order_ids = []
        for index in range(order_count):
            order = Order(
                customer_id=customer_id,
                restaurant_id=restaurant_id,
                idempotency_key=f"{suffix}-{index}",
                request_hash="a" * 64,
                items=[{"name": "test", "quantity": 1, "unit_price_paise": 1000}],
                status="READY",
                payment_status="SUCCEEDED",
                subtotal_paise=1000,
                delivery_fee_paise=100,
                surge_multiplier=1.0,
                total_paise=1100,
                delivery_lat=22.571,
                delivery_lng=88.361,
                expected_delivery_at=datetime.now(timezone.utc) + timedelta(minutes=30),
                ready_at=datetime.now(timezone.utc),
            )
            db.add(order)
            db.flush()
            db.add(Payment(order_id=order.id, amount_paise=1100, status="SUCCEEDED"))
            order_ids.append(order.id)
        db.commit()
        return order_ids


def test_parallel_dispatch_never_creates_two_active_offers_for_one_order(test_session_factory):
    from app.services.dispatch import dispatch_order
    order_id = _seed(test_session_factory, rider_capacity=2, order_count=1)[0]
    with ThreadPoolExecutor(max_workers=16) as pool:
        list(pool.map(dispatch_order, [order_id] * 32))
    with test_session_factory() as db:
        count = db.scalar(select(func.count(DispatchOffer.id)).where(
            DispatchOffer.order_id == order_id,
            DispatchOffer.status.in_(["PENDING", "ACCEPTED"]),
        ))
    assert count == 1


def test_parallel_orders_never_reserve_more_than_rider_capacity(test_session_factory):
    from app.services.dispatch import dispatch_order
    order_ids = _seed(test_session_factory, rider_capacity=1, order_count=2)
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(dispatch_order, order_ids))
    with test_session_factory() as db:
        count = db.scalar(select(func.count(DispatchOffer.id)).where(
            DispatchOffer.rider_id == CURRENT_RIDER_ID,
            DispatchOffer.status.in_(["PENDING", "ACCEPTED"]),
        ))
    assert count <= 1
