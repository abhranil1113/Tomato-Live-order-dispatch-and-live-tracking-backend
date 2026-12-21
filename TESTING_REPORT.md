# Tomato Live Backend — Testing & Verification Report

**Repository:** `Tomato-Live-order-dispatch-and-live-tracking-backend`  
**Date:** 2026-12-21  
**Note:** No secrets, database URLs, Redis tokens, JWT secrets, or webhook secrets are included in this report.

---

## 1. Environment & Preflight

| Item | Value | Status |
|---|---|---|
| Active Python | `Python 3.10.0` | **PARTIAL** (`pyproject.toml` specifies `requires-python = ">=3.12,<3.14"`) |
| pytest | `8.3.4` | **PASS** |
| PostgreSQL | Connected (`GET /health/ready` → `database: "ok"`) | **PASS** |
| Redis | Upstash TLS (`rediss://...`, `PING` → `True`, `GET /health/ready` → `redis: "ok"`) | **PASS** |
| API server | `uvicorn app.main:app --reload --port 8000` | **PASS** |
| Dispatch worker | `python -m app.worker` | **PASS** |
| Docker files | Removed at user request (`Dockerfile`, `Dockerfile.worker`, `docker-compose.yml`, `.dockerignore`) | **N/A** |
| `vercel.json` | Present (`entrypoint = "app.main:app"`, **caveat:** `daemons.dispatch-worker.entrypoint` references the removed `Dockerfile.worker`) | **PARTIAL** |

---

## 2. Commands Actually Executed & Results

1. **Automated unit tests**
   ```powershell
   python -m pytest tests/test_common.py tests/test_payments.py tests/test_state_machine.py tests/test_readiness_and_auth.py
   ```
   Result: **`13 passed in 4.07s`** (**PASS**)

2. **Full 18-step live end-to-end API flow** (against `http://127.0.0.1:8000`, live PostgreSQL, live Upstash Redis, live worker)
   Result: **18/18 steps returned expected `200`/`201` responses** (**PASS**):
   - `GET /health/ready` → `{"status":"ok","checks":{"database":"ok","redis":"ok"}}`
   - `POST /api/eval/actors` → created 5 riders, 1 restaurant, 2 customers
   - `GET /api/auth/me` → roles `customer`, `restaurant`, `rider`
   - `POST /api/orders` → `PLACED`, `total=328`, `total_paise=32800`
   - Duplicate `POST /api/orders` with same `Idempotency-Key` → returned same order ID
   - `POST /api/payments/webhook` (valid HMAC-SHA256) → `payment_status: "SUCCEEDED"`
   - `POST /api/orders/{id}/status` → `ACCEPTED` → `READY`
   - `POST /api/riders/{id}/location` → `Location recorded`
   - `GET /api/riders/{id}/offers` → worker dispatched offer to rider
   - `POST /api/riders/{id}/offers/{offerId}/accept` → offer accepted & rider assigned
   - `GET /api/orders/{id}` → assigned rider + `eta_minutes: 4`
   - `POST /api/orders/{id}/tracking-token` → token issued
   - `GET /api/orders/{id}/track?token=...` (SSE) → received `event: order.update` + `: keep-alive`
   - `POST /api/orders/{id}/status` → `PICKED_UP` → `DELIVERED`
   - `POST /api/support/ask` → grounded answer (`DELIVERED`, `SUCCEEDED`, coordinates, ETA)
   - Final `GET /api/orders/{id}` → `status=DELIVERED`, `payment_status=SUCCEEDED`, `total=328`

3. **Live negative & edge-case checks (M1, M2, M3, M5, M6, M7)**
   All **22/22** checks returned expected status codes (**PASS**):
   - `POST /api/auth/signup` with `role: "restaurant"` → `422`
   - `GET /api/auth/me` without Bearer token → `401` (`UNAUTHENTICATED`)
   - Cross-customer `GET /api/orders/{id}` → `403`
   - Idempotency key reused with different payload → `409`
   - Illegal `PLACED → DELIVERED` → `409`
   - `ACCEPTED` before payment success → `409`
   - Cancel `PLACED → CANCELLED` → `200`
   - `CANCELLED → ACCEPTED` → `409`
   - Missing `X-Signature` → `400`
   - Forged webhook signature → `401`
   - Expired webhook timestamp → `401`
   - Wrong payment amount → `409`
   - Late payment webhook on `CANCELLED` order → `order_status=CANCELLED`, `payment_status=REFUND_REQUIRED`
   - Replayed webhook event ID → `409`
   - Invalid latitude (`999`) → `422`
   - Cross-rider location update → `403`
   - Cross-customer `POST /api/orders/{id}/tracking-token` → `403`
   - Invalid tracking token on SSE → `401`
   - Cross-customer `POST /api/support/ask` → `403`
   - Empty question on `POST /api/support/ask` → `422`
   - Non-admin `POST /api/admin/ops/delays/classify` → `403`
   - `POST /api/support/ask` (`"Why is my order late?"`) → `delay.reason=PAYMENT_PENDING`, `tool_calls=2`

---

## 3. M1–M7 Verification Summary

| Requirement | Status | Evidence / Notes |
|---|---|---|
| **M1** Auth, roles, validation, error format | **PASS** | JWT roles, customer-only signup (`422`), `401`/`403` RBAC, consistent `{error: {code, message, details, request_id}}` |
| **M2** Order state machine & idempotency | **PASS** | Legal lifecycle, illegal transitions rejected (`409`), cancellation rules, duplicate & mismatch idempotency verified |
| **M3** Rider locations & offline detection | **PARTIAL** | Live Redis GEO writes (`geoadd` bug fixed), invalid coords (`422`), cross-rider (`403`) **PASS**. 60s offline sweep not waited out live |
| **M4** Dispatch, 30s expiry, concurrency | **PARTIAL** | Async worker dispatch + offer accept **PASS** live. Multi-worker race tests & 30s expiry not executed against a disposable `TEST_DATABASE_URL` |
| **M5** Live tracking & ETA | **PARTIAL** | Token auth (`403`/`401`), SSE stream (`event: order.update` + `: keep-alive`), Haversine ETA (20 km/h + 4-min buffer, not traffic-aware) **PASS**. Multi-ping ETA change not stress-tested |
| **M6** Payment webhook security | **PASS** | Valid HMAC, missing (`400`), forged (`401`), expired (`401`), wrong amount (`409`), replay (`409`), late payment on `CANCELLED` → `REFUND_REQUIRED` |
| **M7** AI support & delay classification | **PASS** | Grounded tool calls (`get_order_snapshot`, `classify_delay`), cross-customer (`403`), empty question (`422`), non-admin classify (`403`) |

---

## 4. G1 / G2 & Bonus Status

| Item | Status | Notes |
|---|---|---|
| **G1** `tests/integration/test_dispatch_races.py` | **NOT TESTED** | Present in repo (2 existing race tests; uses destructive `Base.metadata.drop_all(engine)`). Requires a **disposable** `TEST_DATABASE_URL` and Redis; missing extra race scenarios are not yet covered |
| **G2** `scripts/simulate_load.py` (200 orders, 100 riders) | **NOT TESTED** | Present in repo; creates orders and marks them `READY` but does **not** verify assignment invariants. Not run against Upstash free-tier Redis |
| **Bonus: 2-order batching** | **PARTIAL** | Implemented in `app/services/dispatch.py` (`batch_group_id`, `_is_batch_compatible`), not load-tested |
| **Bonus: Surge pricing** | **PARTIAL** | Implemented in `app/services/surge.py` and wired into `POST /api/orders`, not load-tested |
| **Bonus: Rate limiting** | **PARTIAL** | Implemented in `app/services/rate_limit.py` (fails closed with `503` when Redis is down — observed live), threshold burst not tested |

---

## 5. Bugs Found & Fixed During Verification

| File | Root Cause | Fix |
|---|---|---|
| `app/services/locations.py` | `pipe.geoadd(key("riders:geo"), {rider_id: (lng, lat)})` passed a `dict` instead of the tuple expected by `redis-py` | Changed to `pipe.geoadd(key("riders:geo"), (lng, lat, rider_id))` |
| `app/schemas.py` | `UserOut.email: EmailStr` rejected `@tomato.local` eval actor emails on `GET /api/auth/me` (`500 INTERNAL_ERROR`) | Changed `UserOut.email` to `str` (`SignupIn`/`LoginIn` keep `EmailStr`) |
| `app/models.py` | Missing `str, enum.Enum` definitions and `PaymentStatus.REFUND_REQUIRED` | Added `UserRole`, `OrderStatus`, `PaymentStatus` (incl. `REFUND_REQUIRED`), `OfferStatus` |
| `app/api/routes/payments.py` | `razorpay_order` held `FOR UPDATE` lock across external HTTP call; late webhook on `CANCELLED` order marked `SUCCEEDED` | Released DB tx before HTTP call; `CANCELLED` orders now transition payment to `REFUND_REQUIRED` |
| `app/api/routes/orders.py` | SSE tracking only polled DB | Subscribed to Redis Pub/Sub channel `tracking:order:{order_id}` with 2s fallback and clean close |
| `app/schemas.py` & `app/api/routes/auth.py` | `SignupIn` advertised `restaurant`/`rider` roles rejected by handler | Restricted `SignupIn.role` to `Literal["customer"] = "customer"` |
| `app/main.py` | No dependency readiness endpoint | Added `GET /health/live` and `GET /health/ready` (checking PostgreSQL + Redis, returning `503` without leaking secrets) |

---

## 6. Deployment Readiness & Next Steps

- Required environment variables on deployment: `DATABASE_URL`, `REDIS_URL` (`rediss://...` for TLS), `SECRET_KEY` (32+ chars in production), `ENABLE_EVAL_ENDPOINTS=true`, `WEBHOOK_SECRET=whsec_aiopen_r2_test`.
- Run `alembic upgrade head` against the production database before starting the API.
- Run two processes: `uvicorn app.main:app --host 0.0.0.0 --port 8000` (API) and `python -m app.worker` (persistent dispatch worker).
- **Recommended next steps before submission:**
  1. Rotate the Upstash Redis token that was shared in chat during debugging.
  2. Push your local commits/changes to your public GitHub repository.
  3. Optionally run `tests/integration/test_dispatch_races.py` against a disposable PostgreSQL DB and `scripts/simulate_load.py` on a non-free-tier Redis instance.

---

## Phase 2 — Advanced Verification

### 1. Python Environment Check
- Command: `py -0p`
- Result: No Python 3.12 or 3.13 interpreter installed on this machine (active interpreter remains `Python 3.10.0`).
- Status: **BLOCKED** for Python 3.12/3.13 venv creation. `pyproject.toml` was **not** modified.

### 2. New Automated Tests Executed
Command:
```powershell
python -m pytest tests/test_common.py tests/test_payments.py tests/test_state_machine.py tests/test_readiness_and_auth.py tests/test_locations_offline.py tests/test_tracking_eta.py -v
```
Result: **`18 passed in 1.98s`** (**PASS**)

New tests added:
- `tests/test_locations_offline.py` (**PASS**, **uses mocked Redis**):
  - `test_cleanup_offline_riders_removes_only_stale_ids` — verifies worker `cleanup_offline_riders()` removes stale rider IDs from `riders:last_seen`, `riders:geo`, and `rider:location:{id}`.
  - `test_cleanup_offline_riders_noop_when_all_fresh` — verifies no Redis pipeline is run when no riders are stale.
  - `test_get_rider_location_returns_none_after_60_seconds` — verifies riders silent > 60s are treated as offline.
  - `test_get_rider_location_returns_data_when_fresh` — verifies fresh rider location payloads are returned accurately.
- `tests/test_tracking_eta.py` (**PASS**, **uses mocked rider location**):
  - `test_eta_decreases_as_rider_moves_closer` — verifies `build_order_snapshot()` recalculates a smaller `eta_minutes` as the rider moves closer to the delivery point (Haversine at 20 km/h + 4-min buffer).

### 3. Blocked / Not Executed Items (Phase 2)
| Item | Status | Exact Reason & How to Run |
|---|---|---|
| **G1** `tests/integration/test_dispatch_races.py` (Tests A–G) | **BLOCKED** | No disposable `TEST_DATABASE_URL` configured. Deliberately not executed against the development database. Run with: `$env:TEST_DATABASE_URL="postgresql+psycopg://..."; python -m pytest tests/integration/test_dispatch_races.py -v` |
| **G2** `scripts/simulate_load.py` (200 orders, 100 riders) | **BLOCKED** | Deliberately not executed against Upstash free-tier Redis to avoid exhausting command quotas. Point at a disposable local/test Redis + disposable PostgreSQL before running. |
| **M5** Live multi-ping SSE integration test | **NOT TESTED** | Initial SSE event + `: keep-alive` verified in Phase 1; ETA calculation verified deterministically in `tests/test_tracking_eta.py`. Continuous multi-ping live stream requires a dedicated test run. |
| **Python 3.12+ venv** | **BLOCKED** | Only `Python 3.10.0` is installed on this host. |

### 4. Files Added in Phase 2
- `tests/test_locations_offline.py`
- `tests/test_tracking_eta.py`
- `TESTING_REPORT.md` (updated with Phase 2 section)
