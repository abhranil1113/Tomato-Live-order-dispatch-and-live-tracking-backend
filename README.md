# Tomato Live — Order Dispatch & Live Tracking Backend

A backend-only implementation of the Tomato Live brief. The API is built with **FastAPI**, **SQLAlchemy 2**, **Alembic**, and **PostgreSQL**. **Redis GEO** stores rider pings and provides nearby-rider lookup; a separate worker consumes dispatch jobs. JWT protects customer, restaurant, rider, and admin actions.

The project intentionally keeps the HTTP API and dispatch worker separate processes while sharing one codebase. This prevents rider search and the 30-second offer wait from running inside an order/status HTTP request.

## 1. Features

### Mandatory requirements

- Email/password signup and signin; JWT access tokens; customer, restaurant, rider, and admin roles.
- Central request validation and a consistent `{"error": {...}}` error envelope.
- Order state machine: `PLACED → ACCEPTED → READY → PICKED_UP → DELIVERED`; cancellation is allowed only from `PLACED` or `ACCEPTED` before rider assignment.
- `Idempotency-Key` on order creation, scoped to the authenticated customer. Reuse with the same request returns the original order; reusing the key with a different body returns `409`.
- Redis GEO rider location ingestion, 5-second client pings, and 60-second online window. PostgreSQL stores a throttled durable location snapshot.
- Async dispatch queue using a PostgreSQL transactional outbox plus Redis queue. READY status changes enqueue work and return without searching for riders.
- 30-second rider offers, sequential fallback to the next nearest rider, and stale-offer recovery.
- Database row locks and a partial unique index prevent two active offers for one order. Pending offers reserve capacity, not just accepted deliveries.
- SSE order tracking with a short-lived tracking token and frequently refreshed ETA based on latest rider location.
- Signed mock payment webhook with timestamp tolerance, HMAC-SHA256 verification, amount validation, and replay rejection.
- Optional Razorpay order creation and Razorpay webhook verification.
- Support answers are grounded in internal order/location tools. When `OPENAI_API_KEY` is configured, a bounded OpenAI Responses API tool-calling loop generates the customer wording; otherwise a deterministic grounded fallback is used. The support response includes its `tool_calls`; when the database cannot verify a delay reason, it says so rather than guessing.
- Evaluation actor hook and required rider-offer listing contract.

### Working bonus features included

1. **Two-order batching:** a rider with one accepted active delivery can be preferred for a second order when pickup points are within 1 km and drop-off points are within the configured batch radius, provided capacity allows it. Both orders receive the same `batch_group_id`.
2. **Surge-aware pricing and load-aware dispatch:** recent restaurant-zone demand relative to online nearby riders increases the delivery fee up to `MAX_SURGE_MULTIPLIER`; candidate scoring also accounts for rider occupancy.
3. **Rate limiting:** Redis fixed-window limits protect signup, login, and support endpoints.

## 2. Architecture

```text
Clients / Automated Evaluator
             |
             v
       FastAPI API (/api)
       |      |       |
       |      |       +---- SSE tracking stream
       |      +------------ JWT / role checks
       +------------------- PostgreSQL transaction
                                |
                       transactional outbox
                                |
                                v
                         Redis job queue
                                |
                                v
                       Dispatch worker process
                         |              |
                         v              v
                  PostgreSQL        Redis GEO
                  row locks          rider pings
                  offer state        last-seen ZSET
```

**PostgreSQL is the source of truth.** Redis is the low-latency location index, presence store, job queue, and tracking pub/sub layer. The outbox is committed in the same transaction as an order state change; the worker relays it to Redis. If a worker or Redis restarts, the worker periodically sweeps PostgreSQL for expired pending offers and READY orders that do not have an active offer. Orders with no eligible rider get a database-backed retry timestamp and are retried with a short backoff.

### How double assignment is prevented

1. `dispatch_order()` locks the target `orders` row with `SELECT ... FOR UPDATE`.
2. It checks for an active `PENDING` or `ACCEPTED` offer.
3. Before creating an offer, it locks the candidate `riders` row and counts that rider's active pending plus accepted offers.
4. The count must be below `riders.capacity`. A PENDING offer already reserves one slot.
5. PostgreSQL enforces a partial unique index on `dispatch_offers.order_id` while the status is `PENDING` or `ACCEPTED`.
6. Accepting an offer locks the order, offer, and rider rows again. It verifies the 30-second deadline, order availability, and capacity before atomically changing the offer to `ACCEPTED` and setting `orders.assigned_rider_id`.

If a rider accepts after the deadline, the API marks the offer `EXPIRED`, creates a new outbox dispatch job, and returns `409`. The next worker pass offers the order to a different rider. An expired offer can never be accepted.

### How location writes scale

Every ping writes to Redis GEO (`GEOADD`), a last-seen sorted set (`ZADD`), and a small location hash. The worker uses a radius query and checks the presence timestamp so stale GEO members are not eligible. PostgreSQL is updated less frequently (`LOCATION_DB_PERSIST_SECONDS`) as a durable snapshot rather than on every 5-second ping. A rider with no ping for 60 seconds is treated as offline and is removed from the GEO set by the worker's presence cleanup path.

## 3. API contract

Interactive OpenAPI documentation is available at **`/docs`** and the OpenAPI JSON at **`/openapi.json`**.

### Authentication

`POST /api/auth/signup`

```json
{
  "email": "customer@example.com",
  "password": "a-strong-password-123",
  "full_name": "A Customer",
  "role": "customer"
}
```

Public signup is intentionally limited to customers to prevent privilege escalation. Create restaurant/rider/admin accounts using the admin endpoint after bootstrapping the first admin, or use the evaluation actor hook for the evaluator.

`POST /api/auth/login`

```json
{"email":"customer@example.com","password":"a-strong-password-123"}
```

Both return `access_token`, `token_type`, `expires_in`, and `user`. Send `Authorization: Bearer <access_token>` for protected endpoints.

### Create an order

`POST /api/orders`

Required header: `Idempotency-Key: <unique-per-customer-key>`

```json
{
  "restaurant_id": "<restaurant-user-id>",
  "items": [
    {"name": "Tomato Burger", "quantity": 2, "unit_price_paise": 14900}
  ],
  "delivery_lat": 22.5726,
  "delivery_lng": 88.3639,
  "delivery_fee_paise": 3000,
  "customer_note": "Call on arrival"
}
```

Amounts are integer **paise**. The API computes subtotal, surge-adjusted delivery fee, and total. The response includes the required `id`, `status`, and `total` fields, plus `total_paise`, payment status, ETA, and tracking data.

### Payment before restaurant acceptance

An order begins as `PLACED` / `PENDING` payment. Restaurant status changes to `ACCEPTED` are rejected until the payment webhook has been verified and the payment is `SUCCEEDED`.

The evaluation webhook is:

`POST /api/payments/webhook`

Header format:

```text
X-Signature: t=<unix-seconds>,v1=<hex-hmac-sha256>
```

Signature input is exactly:

```text
HMAC_SHA256(WEBHOOK_SECRET, "<t>.<raw HTTP body>")
```

Example body (amount is paise and must exactly match `total_paise`):

```json
{
  "id": "evt_payment_001",
  "type": "payment.succeeded",
  "data": {"order_id": "<order-id>", "amount": 32800}
}
```

The required test secret is configured by default in `.env.example` as `whsec_aiopen_r2_test`. Set it as a deployment environment variable. Sign the raw body bytes exactly; do not parse and re-serialize the JSON before signing. Timestamps outside `WEBHOOK_TOLERANCE_SECONDS` are rejected. Reusing an event ID returns `409`.

### Restaurant state transitions

`POST /api/orders/{id}/status`

```json
{"status":"ACCEPTED"}
```

The owning restaurant (or admin) may move the order to `ACCEPTED`, then `READY`. Marking it `READY` writes an outbox event in the same PostgreSQL transaction; the worker then starts dispatch asynchronously.

### Rider location and offers

`POST /api/riders/{rider_id}/location`

```json
{"lat":22.5726,"lng":88.3639,"heading":90,"speed_kmh":22}
```

Riders should ping about every 5 seconds. A rider can only update their own location; admins can inspect/update any rider.

`GET /api/riders/{rider_id}/offers` returns the required shape:

```json
{"offers":[{"offer_id":"<offer-id>","order_id":"<order-id>"}]}
```

`POST /api/riders/{rider_id}/offers/{offer_id}/accept` accepts an offer. Expired offers return `409` and trigger fallback dispatch.

### Order retrieval and real-time tracking

`GET /api/orders/{id}` returns the order snapshot.

First call `POST /api/orders/{id}/tracking-token` as the customer. It returns a five-minute `tracking_token`. Then connect to:

`GET /api/orders/{id}/track?token=<tracking_token>`

The endpoint emits `order.update` SSE events. The stream is finite (25 updates / approximately 50 seconds) to fit a serverless function duration; clients should reconnect using a freshly minted tracking token. `GET /api/orders/{id}` remains the authoritative snapshot endpoint.

### Grounded customer support and ops classification

`POST /api/support/ask`

```json
{"order_id":"<order-id>","question":"Where is my order?"}
```

Support returns an answer, a real order snapshot, and the exact internal `tool_calls` used. Ask a question containing “why late” or “delay” to invoke the delay classifier. The admin endpoint `POST /api/admin/ops/delays/classify` classifies a bounded set of open orders for operations.

### Evaluation actor hook

Enable with `ENABLE_EVAL_ENDPOINTS=true` only on the evaluator deployment.

`POST /api/eval/actors`

```json
{
  "riders": 100,
  "restaurants": 1,
  "customers": 200,
  "near": {"lat": 22.5726, "lng": 88.3639},
  "rider_capacity": 2
}
```

Response uses the exact required structure:

```json
{
  "riders": [{"id":"...","token":"...","capacity":2}],
  "restaurants": [{"id":"...","token":"..."}],
  "customers": [{"id":"...","token":"..."}]
}
```

Riders are seeded online around the supplied `near` coordinates. Their tokens are usable directly as bearer tokens. Treat this endpoint as privileged test-only functionality; turn it off after evaluation.

## 4. Local setup

Requirements: Python 3.12, Docker Desktop, and Git.

```bash
# 1. Create your local environment file
cp .env.example .env

# 2. Start PostgreSQL, Redis, API, migrations, and the worker
#    Docker Compose runs Alembic before API/worker startup.
docker compose up --build
```

API: `http://localhost:8000`

Swagger: `http://localhost:8000/docs`

Rebuild after dependency changes:

```bash
docker compose up --build
```

Bootstrap the first admin after migrations (PowerShell example):

```powershell
$env:ADMIN_EMAIL="admin@example.com"
$env:ADMIN_PASSWORD="a-long-random-password"
python scripts/create_admin.py
```

Run outside Docker:

```bash
python -m venv .venv
# Windows PowerShell: .venv\Scripts\Activate.ps1
# macOS/Linux: source .venv/bin/activate
pip install -r requirements-dev.txt
cp .env.example .env
alembic upgrade head
uvicorn app.main:app --reload
```

Run the worker in a second terminal:

```bash
python -m app.worker
```

## 5. Tests and simulator

Fast unit tests:

```bash
pip install -r requirements-dev.txt
pytest -q
```

Dispatch concurrency tests use a **disposable PostgreSQL database** (they create/drop the project tables). Run them only against a dedicated test database:

```bash
# PowerShell
$env:TEST_DATABASE_URL="postgresql+psycopg://postgres:postgres@localhost:5432/tomato_live_test"
pytest -q -m integration

# macOS/Linux
TEST_DATABASE_URL="postgresql+psycopg://postgres:postgres@localhost:5432/tomato_live_test" pytest -q -m integration
```

The simulator creates the requested evaluation actors, creates and pays orders, advances them to READY, and moves riders every five seconds:

```bash
python scripts/simulate_load.py --base-url http://localhost:8000 --orders 200 --riders 100 --duration-seconds 120
```

The worker must be running in another terminal. The default simulator sends orders concurrently (20 at a time); tune `--concurrency` if you are testing a smaller machine.

## 6. Vercel deployment

Vercel's current Python framework preset detects FastAPI and loads the ASGI `app` from `app/main.py` / `app.main:app`. This repository includes `vercel.json` and a worker Dockerfile for a Vercel Daemon. Vercel Daemons are a suitable place for a continuously running Redis queue consumer; the daemon is separate from the request-driven API function.

1. Push this repository to GitHub and import it into Vercel.
2. Provision PostgreSQL (for example Neon) and Redis (for example Upstash). Use the provider's pooled PostgreSQL URL for serverless connections when available.
3. Add the variables from `.env.example` in Vercel Project → Settings → Environment Variables. At minimum set `DATABASE_URL`, `REDIS_URL`, `SECRET_KEY`, `WEBHOOK_SECRET=whsec_aiopen_r2_test`, `ENABLE_EVAL_ENDPOINTS=true`, and `APP_ENV=production`.
4. Set Razorpay variables only when enabling Razorpay Checkout: `RAZORPAY_KEY_ID`, `RAZORPAY_KEY_SECRET`, and `RAZORPAY_WEBHOOK_SECRET`.
5. Run `alembic upgrade head` once against the production database before sending traffic. This can be done from a trusted local environment using the production `DATABASE_URL` or from a controlled release job. Do not run schema migrations at every API cold start.
6. Deploy to production. The API is served by Vercel's Python runtime; the `dispatch-worker` daemon is built from `Dockerfile.worker` and runs `python -m app.worker` in the `bom1` region.
7. Check the API `/health`, Swagger `/docs`, and the Daemon logs in the Vercel dashboard. Confirm the daemon is running before submitting READY orders.
8. Disable `ENABLE_EVAL_ENDPOINTS` after evaluation, unless the evaluator requires it to remain enabled.

**Do not run this worker inside an HTTP request.** The worker uses a durable outbox + Redis queue and runs independently. Vercel Daemons currently start for production deployments; test the worker image locally with Docker during development.

Useful official deployment references:
- https://vercel.com/docs/frameworks/backend/fastapi
- https://vercel.com/docs/functions/runtimes/python
- https://changelog.vercel.com/docs/daemons

## 7. Environment variables

| Variable | Purpose |
|---|---|
| `DATABASE_URL` | PostgreSQL connection URL |
| `REDIS_URL` | Redis connection URL |
| `SECRET_KEY` | JWT signing secret; use a strong random value |
| `ENABLE_EVAL_ENDPOINTS` | Turns on `/api/eval/actors` |
| `WEBHOOK_SECRET` | HMAC secret for the required mock webhook |
| `WEBHOOK_TOLERANCE_SECONDS` | Timestamp replay window |
| `RAZORPAY_KEY_ID` / `RAZORPAY_KEY_SECRET` | Razorpay Checkout order creation |
| `RAZORPAY_WEBHOOK_SECRET` | Razorpay webhook verification |
| `OPENAI_API_KEY` / `OPENAI_MODEL` | Optional AI support phrasing with server-executed function tools |
| `DISPATCH_RADIUS_KM` | Rider search radius |
| `OFFER_TTL_SECONDS` | Offer acceptance deadline (30 seconds by default) |
| `RIDER_OFFLINE_SECONDS` | Online-presence cutoff (60 seconds by default) |
| `BATCH_RADIUS_KM` | Max drop-off distance for two-order batch |
| `MAX_SURGE_MULTIPLIER` | Surge fee ceiling |

Never commit `.env` or real credentials. The `.env.example` includes only local/demo defaults and the exact mock webhook test secret required in the brief.

## 8. Important production considerations

- The mock evaluation webhook and real Razorpay webhook are distinct signature contracts. Do not use the mock `X-Signature` logic for real Razorpay events.
- The mock webhook expects the amount in paise. A mismatch is rejected.
- `Idempotency-Key` is unique per customer, not globally. Store the key with the request hash.
- Redis GEO is a hot location index, not the durable order/payment source of truth.
- For higher throughput, run multiple worker daemon instances. Database row locks and unique constraints coordinate competing workers; tune PostgreSQL pool sizes and Redis connection limits to the deployment plan.
- Use a short-lived tracking token instead of putting the user's long-lived JWT in a URL. SSE clients should renew the token when reconnecting.
- Replace the simple urban ETA speed model with a route/traffic provider before production. The included ETA is a deterministic approximation, not a traffic guarantee.
- For real customer refunds, cancellation after payment needs a separate refund workflow and a verified provider refund webhook. The current state machine only permits cancellation before rider assignment.
