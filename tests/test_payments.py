import hashlib
import hmac
import time

import pytest
from fastapi import HTTPException

from app.core.config import settings
from app.services.payments import verify_eval_webhook_signature


def _header(secret: str, body: bytes, timestamp: int) -> str:
    digest = hmac.new(secret.encode(), str(timestamp).encode() + b"." + body, hashlib.sha256).hexdigest()
    return f"t={timestamp},v1={digest}"


def test_valid_eval_signature_is_accepted(monkeypatch):
    monkeypatch.setattr(settings, "webhook_secret", "test-secret")
    monkeypatch.setattr(settings, "webhook_tolerance_seconds", 300)
    body = b'{"id":"evt-1","type":"payment.succeeded"}'
    timestamp = int(time.time())
    _, payload_hash = verify_eval_webhook_signature(body, _header("test-secret", body, timestamp), now=timestamp)
    assert payload_hash == hashlib.sha256(body).hexdigest()


def test_forged_signature_is_rejected(monkeypatch):
    monkeypatch.setattr(settings, "webhook_secret", "test-secret")
    monkeypatch.setattr(settings, "webhook_tolerance_seconds", 300)
    body = b'{"id":"evt-1"}'
    timestamp = int(time.time())
    with pytest.raises(HTTPException) as error:
        verify_eval_webhook_signature(body, "t=" + str(timestamp) + ",v1=" + "0" * 64, now=timestamp)
    assert error.value.status_code == 401


def test_old_signature_is_rejected(monkeypatch):
    monkeypatch.setattr(settings, "webhook_secret", "test-secret")
    monkeypatch.setattr(settings, "webhook_tolerance_seconds", 30)
    body = b'{"id":"evt-1"}'
    timestamp = 1_600_000_000
    with pytest.raises(HTTPException) as error:
        verify_eval_webhook_signature(body, _header("test-secret", body, timestamp), now=timestamp + 31)
    assert error.value.status_code == 401
