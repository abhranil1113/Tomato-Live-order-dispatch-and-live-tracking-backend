import logging
import time
import uuid

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware

from app.api.routes import admin, auth, eval, notifications, orders, payments, riders, support
from app.core.config import settings
from app.core.errors import register_error_handlers

logging.basicConfig(level=logging.INFO)

app = FastAPI(
    title=settings.app_name,
    description="Backend for food-order dispatch, rider tracking, payments, and grounded customer support.",
    version="1.0.0",
    docs_url="/docs",
    redoc_url="/redoc",
    openapi_url="/openapi.json",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "Idempotency-Key", "X-Signature", "X-Razorpay-Signature", "Last-Event-ID"],
    expose_headers=["X-Request-ID"],
)


@app.middleware("http")
async def request_context(request: Request, call_next):
    request_id = request.headers.get("X-Request-ID") or str(uuid.uuid4())
    request.state.request_id = request_id
    started = time.perf_counter()
    response = await call_next(request)
    response.headers["X-Request-ID"] = request_id
    response.headers["X-Process-Time-Ms"] = str(round((time.perf_counter() - started) * 1000, 2))
    return response


register_error_handlers(app)

for route in (
    auth.router,
    orders.router,
    riders.router,
    payments.router,
    support.router,
    eval.router,
    admin.router,
    notifications.router,
    notifications.admin_ops_router,
):
    app.include_router(route, prefix=settings.api_v1_prefix)


@app.get("/", tags=["Health"])
def root():
    return {"service": "tomato-live", "status": "ok", "docs": "/docs"}


@app.get("/health", tags=["Health"])
@app.get("/health/live", tags=["Health"])
def health():
    return {"status": "ok", "service": "tomato-live-api"}


@app.get("/ready", tags=["Health"])
@app.get("/health/ready", tags=["Health"])
def ready():
    from fastapi.responses import JSONResponse
    from sqlalchemy import text

    from app.core.database import SessionLocal
    from app.core.redis_client import get_redis

    checks = {"database": "ok", "redis": "ok"}
    status_code = 200
    try:
        with SessionLocal() as db:
            db.execute(text("SELECT 1"))
    except Exception:
        checks["database"] = "unavailable"
        status_code = 503
    try:
        get_redis().ping()
    except Exception:
        checks["redis"] = "unavailable"
        status_code = 503
    return JSONResponse(status_code=status_code, content={"status": "ok" if status_code == 200 else "degraded", "checks": checks})
