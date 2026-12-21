# Tomato Live — System Architecture

This document describes the architecture, data flow, concurrency invariants, and key design trade-offs of the **Tomato Live** order dispatch and live tracking backend.

---

## 1. High-Level Architecture

The system runs as **two separate processes** sharing one codebase, backed by **PostgreSQL** (durable source of truth) and **Redis** (low-latency GEO index, job queue, Pub/Sub, and rate limiter).

```text
Clients / Automated Evaluator
             |
             v
    FastAPI HTTP API (app/main.py)
      |-- JWT Auth & RBAC (customer, restaurant, rider, admin)
      |-- Order Lifecycle & Idempotency
      |-- Payment Webhooks (Mock HMAC & Razorpay)
      |-- Rider Location Ingestion (5s pings)
      |-- SSE Tracking & Notification Streams
      |-- Grounded AI Support (tool calls)
             |
             +------------------------+
             v                        v
        PostgreSQL                  Redis
   (Source of Truth)      (GEO, Queue, Pub/Sub, Rate Limit)
   - orders               - riders:geo
   - dispatch_offers      - riders:last_seen
   - payments             - rider:location:{id}
   - outbox_events        - jobs:queue / jobs:delayed
   - notifications        - tracking:order:{id}
   - scheduled_jobs       - notifications:user:{id}
             ^                        ^
             |                        |
             +---- Dispatch Worker ---+
                   (python -m app.worker)
                   - Relays outbox_events
                   - Runs dispatch_order()
                   - Sweeps expired 30s offers
                   - Sweeps offline 60s riders
                   - Processes scheduled_jobs (3/5/7/10m reminders)
                   - Runs periodic notification retention cleanup
```

---

## 2. Core Walkthrough Questions

### How double assignment is prevented
Double assignment is prevented at **both** the application locking layer and the database constraint layer:

1. **Consistent lock ordering (`Order → Offer → Rider`):** Both `dispatch_order()` (`app/services/dispatch.py`) and `accept_offer()` (`app/api/routes/riders.py`) lock the `orders` row with `SELECT ... FOR UPDATE` before modifying offers or assigning a rider.
2. **Capacity reservation on `PENDING` offers:** When an offer is created, it reserves a slot immediately. Active load counts both `PENDING` and `ACCEPTED` offers against `riders.capacity`.
3. **Database partial unique index:** PostgreSQL enforces `uq_dispatch_offer_one_active_per_order` on `dispatch_offers(order_id) WHERE status IN ('PENDING', 'ACCEPTED')`. Even if two workers race, only one active offer can ever exist for an order.

### What happens when a rider accepts after the 30-second timeout
1. Inside `accept_offer()`, the database `expires_at` timestamp (not Redis) is authoritative.
2. If `offer.status == "PENDING"` and `offer.expires_at <= now`:
   - The offer is atomically marked `EXPIRED`.
   - If the order is still `READY` and unassigned, a new `dispatch_order` event is enqueued into `outbox_events`.
   - The API returns `409 Conflict`.
3. The worker offers the order to the next eligible rider who has not already been tried.
4. A background sweep (`sweep_expired_offers()`) also catches expired offers even if no late acceptance arrives or if Redis restarts.

### How rider location writes scale
1. **Hot path in Redis:** Each 5-second ping writes only to Redis (`GEOADD riders:geo`, `ZADD riders:last_seen`, `HSET rider:location:{id}`) in a single pipeline transaction.
2. **Throttled durable writes to PostgreSQL:** PostgreSQL (`riders.last_lat`, `riders.last_lng`, `riders.last_location_at`) is updated only once every `LOCATION_DB_PERSIST_SECONDS` (default 30s) per rider, cutting DB write load by ~6x.
3. **60-second offline detection:** Both the worker (`cleanup_offline_riders()`) and dispatch candidate lookup (`_nearby_rider_ids()`) ignore or remove riders whose `last_seen` score is older than `RIDER_OFFLINE_SECONDS` (60s).

---

## 3. Dispatch & Scoring (`app/services/dispatch.py`)

When an order transitions to `READY`, the HTTP request **never** searches for riders. It writes an `OutboxEvent(topic="dispatch_order")` in the same transaction as the status update. The worker picks it up asynchronously:

1. Queries nearby online riders within `DISPATCH_RADIUS_KM` via Redis GEO (with a fresh-snapshot PostgreSQL fallback if Redis is empty).
2. Excludes already-tried riders, unavailable riders, and riders at capacity (`active_count >= rider.capacity`).
3. Enforces two-order route batching compatibility (pickup ≤ 1.0 km, drop-off ≤ `BATCH_RADIUS_KM`) before allowing an occupied rider to take a second order.
4. Ranks all eligible candidates using `_score_candidate(distance_km, active_count, is_batch_compatible)`:
   - Lower score is better: `distance_km + active_count * 1.5 - (0.75 if is_batch_compatible else 0.0)`.
   - Deterministic tie-breaking: `(score, distance_km, rider.id)`.
5. Only mutates `batch_group_id` on the existing order for the single winning candidate.

---

## 4. Transactional Outbox, Notifications & Scheduled Jobs

- **Order & payment atomicity:** Payments (`mock` and `Razorpay`), order status transitions (`ACCEPTED`, `READY`, `PICKED_UP`, `DELIVERED`, `CANCELLED`), and rider assignments enqueue `OutboxEvent(topic="notification", ...)` **inside the same PostgreSQL transaction** as the business state change.
- **At-least-once relay with idempotent effects:** `relay_outbox()` claims pending rows with `FOR UPDATE SKIP LOCKED`. For notifications, it persists the `Notification` row and sets `published_at` in one transaction (using `commit=False` savepoints), and publishes to Redis Pub/Sub only **after** commit.
- **Scheduled reminders (`app/services/scheduler.py`):** Accepting an offer atomically schedules 4 elapsed-time reminder jobs (`NOTIFICATION_REMINDER_MINUTES=3,5,7,10`) in the same transaction using savepoints. Delivering or cancelling an order cancels pending reminders; stale `PROCESSING` locks are recovered using `FOR UPDATE SKIP LOCKED`.
- **Retention cleanup:** The worker periodically deletes notifications older than `NOTIFICATION_RETENTION_DAYS` (default 30) in bounded batches.

---

## 5. Realtime Tracking & ETA (`app/services/tracking.py`)

- Customers request a short-lived (5-minute) tracking token via `POST /api/orders/{id}/tracking-token` so long-lived JWTs are never placed in query strings.
- `GET /api/orders/{id}/track?token=...` streams SSE events via Redis Pub/Sub (`tracking:order:{order_id}`) with a 2-second snapshot fallback and clean unsubscribe on disconnect.
- **ETA model:** Deterministic Haversine estimate assuming 20 km/h urban speed plus a 4-minute handoff buffer (`max(1, round((distance_km / 20.0) * 60 + 4))`). It is not traffic-aware.
- **User notification SSE (`GET /api/notifications/stream`):** Uses durable PostgreSQL `Last-Event-ID` replay in paginated batches of 50 ordered by `(created_at, id)`, deduplicates IDs seen across replay and Pub/Sub, and isolates every query by the authenticated `user_id`.

---

## 6. Security & Payments

- **Auth:** JWT Bearer tokens with role checks (`customer`, `restaurant`, `rider`, `admin`). Public signup is strictly `customer`-only.
- **Order idempotency:** `UniqueConstraint("customer_id", "idempotency_key")` plus `request_hash` conflict detection (`409` on payload mismatch).
- **Payment webhooks:**
  - Mock webhook verifies `X-Signature: t=<unix>,v1=<hex HMAC-SHA256(secret, "<t>.<raw body>")>`, enforces timestamp tolerance, checks exact `amount` in paise, and deduplicates `event_id` in `payment_webhook_events`.
  - Late payment webhooks arriving for a `CANCELLED` order never re-enter dispatch; they transition payment status to `REFUND_REQUIRED`.
  - Razorpay order creation releases the DB transaction before the external HTTP call so no row lock is held across the network.

---

## 7. AI Support (`app/services/support_tools.py`)

`POST /api/support/ask` reads real order state via scoped internal tools (`get_order_snapshot` and `classify_delay`). When `OPENAI_API_KEY` is configured, a bounded OpenAI Responses API tool-calling loop generates the phrasing; otherwise a deterministic grounded response is returned. The API returns the exact `tool_calls` used and never invents an unverified status or delay reason.

---

## 8. Key Source Map

| Path | Responsibility |
|---|---|
| `app/main.py` | FastAPI app, middleware, CORS, `/health/live`, `/health/ready`, `/docs` |
| `app/models.py` | All SQLAlchemy 2 models, enums, constraints, and indexes |
| `app/schemas.py` | Pydantic request/response schemas |
| `app/worker.py` | Persistent dispatch, outbox relay, expiry/offline sweep, scheduler, cleanup |
| `app/services/dispatch.py` | GEO lookup, load-aware candidate scoring, batching, offer creation/expiry |
| `app/services/locations.py` | Redis GEO ingestion, throttled DB snapshot, 60s staleness filter |
| `app/services/queue.py` | Transactional outbox relay (`FOR UPDATE SKIP LOCKED`) & delayed job promotion |
| `app/services/notifications.py` | Idempotent notification persistence & Redis Pub/Sub publish |
| `app/services/scheduler.py` | Reminder scheduling, cancellation, stale-lock recovery, retention cleanup |
| `app/services/tracking.py` | Order snapshot builder, Haversine ETA, tracking event publisher |
| `app/services/payments.py` | HMAC-SHA256 signature verification & timestamp replay check |
| `app/services/support_tools.py` | Grounded order snapshot & delay classification tools |
| `openapi.yaml` | Exported OpenAPI specification (34 paths) |
