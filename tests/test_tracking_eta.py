from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

from app.services.tracking import build_order_snapshot


def test_eta_decreases_as_rider_moves_closer(monkeypatch):
    order = SimpleNamespace(
        id="order-1",
        status="PICKED_UP",
        payment_status="SUCCEEDED",
        total_paise=32800,
        surge_multiplier=1.0,
        restaurant_id="rest-1",
        assigned_rider_id="rider-1",
        delivery_lat=22.5726,
        delivery_lng=88.3639,
        expected_delivery_at=datetime(2026, 12, 21, 12, 0, 0, tzinfo=timezone.utc),
        batch_group_id=None,
    )
    restaurant = SimpleNamespace(id="rest-1", name="Test Kitchen", lat=22.5726, lng=88.3639)
    db = MagicMock()
    db.get.return_value = restaurant

    # Rider starts ~5.5 km away
    monkeypatch.setattr(
        "app.services.tracking.get_rider_location",
        lambda _rid: {"lat": 22.6226, "lng": 88.3639, "heading": 180.0, "speed_kmh": 20.0, "updated_at": "2026-12-21T11:30:00+00:00"},
    )
    far_snapshot = build_order_snapshot(db, order)

    # Rider moves to ~0.1 km away
    monkeypatch.setattr(
        "app.services.tracking.get_rider_location",
        lambda _rid: {"lat": 22.5735, "lng": 88.3639, "heading": 180.0, "speed_kmh": 20.0, "updated_at": "2026-12-21T11:45:00+00:00"},
    )
    near_snapshot = build_order_snapshot(db, order)

    assert far_snapshot["eta_minutes"] is not None
    assert near_snapshot["eta_minutes"] is not None
    assert near_snapshot["eta_minutes"] < far_snapshot["eta_minutes"]
