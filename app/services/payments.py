import hashlib
import hmac
import time

from fastapi import HTTPException, status

from app.core.config import settings


def verify_eval_webhook_signature(raw_body: bytes, signature_header: str, now: int | None = None) -> tuple[int, str]:
    """Verify the required X-Signature: t=<unix>,v1=<hex> contract."""
    parts: dict[str, str] = {}
    for part in signature_header.split(","):
        if "=" in part:
            name, value = part.split("=", 1)
            parts[name.strip()] = value.strip()
    try:
        timestamp = int(parts["t"])
        supplied = parts["v1"]
    except (KeyError, ValueError) as exc:
        raise HTTPException(status_code=400, detail="Malformed X-Signature header") from exc

    current = now if now is not None else int(time.time())
    if abs(current - timestamp) > settings.webhook_tolerance_seconds:
        raise HTTPException(status_code=401, detail="Webhook timestamp is outside the allowed tolerance")

    message = str(timestamp).encode("ascii") + b"." + raw_body
    expected = hmac.new(settings.webhook_secret.encode("utf-8"), message, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, supplied):
        raise HTTPException(status_code=401, detail="Invalid webhook signature")
    return timestamp, hashlib.sha256(raw_body).hexdigest()


def verify_razorpay_webhook_signature(raw_body: bytes, signature: str) -> bool:
    secret = settings.razorpay_webhook_secret
    if not secret:
        return False
    expected = hmac.new(secret.encode(), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)
