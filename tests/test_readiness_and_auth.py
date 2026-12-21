from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.main import app
from app.models import PaymentStatus
from app.schemas import SignupIn


def test_signup_schema_is_customer_only():
    valid = SignupIn(email="cust@example.com", password="StrongPassword1!", full_name="Test Customer")
    assert valid.role == "customer"

    for forbidden_role in ("restaurant", "rider", "admin"):
        with pytest.raises(ValidationError):
            SignupIn(
                email="bad@example.com",
                password="StrongPassword1!",
                full_name="Bad Actor",
                role=forbidden_role,
            )


def test_payment_status_includes_refund_required():
    assert PaymentStatus.REFUND_REQUIRED.value == "REFUND_REQUIRED"


def test_health_live_endpoint():
    client = TestClient(app)
    response = client.get("/health/live")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


def test_health_ready_returns_503_when_dependencies_fail(monkeypatch):
    def _fail_db():
        raise RuntimeError("secret-db-password")

    def _fail_redis():
        raise RuntimeError("secret-redis-token")

    monkeypatch.setattr("app.core.database.SessionLocal", _fail_db)
    monkeypatch.setattr("app.core.redis_client.get_redis", _fail_redis)

    client = TestClient(app)
    response = client.get("/health/ready")
    assert response.status_code == 503
    body = response.json()
    assert body["status"] == "degraded"
    assert body["checks"] == {"database": "unavailable", "redis": "unavailable"}
    assert "secret" not in response.text


def test_health_ready_returns_200_when_dependencies_ok(monkeypatch):
    mock_session = MagicMock()
    mock_session.__enter__.return_value = mock_session
    mock_session.__exit__.return_value = False

    mock_redis = MagicMock()
    mock_redis.ping.return_value = True

    monkeypatch.setattr("app.core.database.SessionLocal", lambda: mock_session)
    monkeypatch.setattr("app.core.redis_client.get_redis", lambda: mock_redis)

    client = TestClient(app)
    response = client.get("/health/ready")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "checks": {"database": "ok", "redis": "ok"}}


def test_openapi_docs_and_required_paths():
    client = TestClient(app)
    docs = client.get("/docs")
    assert docs.status_code == 200
    spec = client.get("/openapi.json").json()
    paths = spec["paths"]
    for required in (
        "/health/live",
        "/health/ready",
        "/api/orders",
        "/api/orders/{order_id}",
        "/api/orders/{order_id}/status",
        "/api/orders/{order_id}/track",
        "/api/riders/{rider_id}/location",
        "/api/riders/{rider_id}/offers",
        "/api/riders/{rider_id}/offers/{offer_id}/accept",
        "/api/payments/webhook",
        "/api/eval/actors",
        "/api/support/ask",
    ):
        assert required in paths, f"Missing OpenAPI path: {required}"
