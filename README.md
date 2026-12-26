# Tomato Live — Order Dispatch & Live Tracking Backend

A backend-only implementation of the Tomato Live order dispatch and real-time tracking system.

Built with **Python 3.12, FastAPI, SQLAlchemy 2, PostgreSQL, Alembic, Redis, and Server-Sent Events (SSE)**.

Tomato Live handles order creation, payment verification, restaurant order processing, automatic rider assignment, live rider location tracking, and customer support.

The architecture separates HTTP request handling from asynchronous dispatch processing. A dedicated background worker consumes dispatch jobs so that rider searches and offer timeouts never block order or status API requests.

---

## Table of Contents

1. [Features](#1-features)
2. [Architecture](#2-architecture)
3. [Dispatch Concurrency and Safety](#3-dispatch-concurrency-and-safety)
4. [Technology Stack](#4-technology-stack)
5. [API Documentation](#5-api-documentation)
6. [Authentication](#6-authentication)
7. [Order Management](#7-order-management)
8. [Payment Integration](#8-payment-integration)
9. [Rider Location and Dispatch](#9-rider-location-and-dispatch)
10. [Real-Time Tracking](#10-real-time-tracking)
11. [AI-Powered Customer Support](#11-ai-powered-customer-support)
12. [Evaluation Test Hooks](#12-evaluation-test-hooks)
13. [Local Development Setup](#13-local-development-setup)
14. [Environment Variables](#14-environment-variables)
15. [Database Migrations](#15-database-migrations)
16. [Testing](#16-testing)
17. [Load Simulation](#17-load-simulation)
18. [Cloud Deployment](#18-cloud-deployment)
19. [Security Considerations](#19-security-considerations)
20. [Engineering Considerations](#20-engineering-considerations)

---

# 1. Features

## Mandatory Requirements

### M1. Authentication and Authorization

- JWT-based authentication.
- Customer, restaurant, rider, and admin roles.
- Email/password registration and login.
- Role-based access control.
- Request validation.
- Consistent error response format:

```json
{
  "error": {
    "code": "ERROR_CODE",
    "message": "Description of the error"
  }
}
```

### M2. Order Management and State Machine

Supported order lifecycle:

```text
PLACED → ACCEPTED → READY → PICKED_UP → DELIVERED
```

- Only legal state transitions are allowed.
- Cancellation is restricted to eligible pre-assignment states.
- Order creation requires an `Idempotency-Key` header.
- Repeated requests with the same key and payload return the original order.
- Reusing the same key with a different payload returns HTTP 409.
- Payment must succeed before restaurant acceptance.

### M3. Rider Location Management

- Redis GEO stores frequently updated rider coordinates.
- Riders send location updates approximately every five seconds.
- Redis maintains rider presence and last-seen timestamps.
- Riders without a location update for 60 seconds are considered offline.
- PostgreSQL stores throttled durable location snapshots.
- Nearby riders are searched using geographic distance.

### M4. Asynchronous Dispatch

- Dispatch is triggered when an order becomes `READY`.
- A PostgreSQL transactional outbox records dispatch events.
- Redis provides the dispatch job queue.
- A separate background worker processes dispatch jobs.
- The nearest eligible rider receives an offer.
- Offers expire after 30 seconds.
- Expired offers trigger fallback to the next eligible rider.
- Database locking and constraints protect against concurrent assignments.
- Pending offers reserve rider capacity.

### M5. Real-Time Tracking

- Server-Sent Events (SSE) provide real-time order updates.
- Customers receive rider location and order status updates.
- ETA is recalculated using the latest available rider location.
- Short-lived tracking tokens protect tracking subscriptions.

### M6. Payment Processing

- Signed mock payment webhook.
- HMAC-SHA256 signature verification.
- Timestamp tolerance validation.
- Idempotent webhook processing.
- Payment amount validation.
- Optional Razorpay order creation and webhook integration.

### M7. AI-Powered Customer Support

- Answers questions such as:
  - Where is my order?
  - Why is my order late?
- Uses internal tools to retrieve actual order and rider information.
- Does not invent order status or delay reasons.
- Optional OpenAI-powered response generation through tool calling.
- Deterministic fallback when an OpenAI API key is not configured.
- Operations endpoint for delay classification.

## Bonus Features

1. **Two-order batching:** A rider can be considered for a second order when pickup and drop-off locations satisfy the configured distance conditions and rider capacity allows it.
2. **Surge-aware pricing:** Delivery fees can increase according to recent demand relative to nearby available riders.
3. **Load-aware dispatch:** Candidate selection considers rider occupancy.
4. **Rate limiting:** Redis-based rate limits protect signup, login, and customer support endpoints.

---

# 2. Architecture

```text
                  Clients / Automated Evaluator
                              |
                              v
                    FastAPI Application
                              |
             +----------------+----------------+
             |                |                |
             v                v                v
       Authentication     Order API       Tracking API
             |                |                |
             |                v                |
             |          PostgreSQL             |
             |                |                |
             |          Transactional          |
             |             Outbox              |
             |                |                |
             |                v                |
             |           Redis Queue            |
             |                |                |
             |                v                |
             |       Background Worker         |
             |                |                |
             |          +-----+------+         |
             |          |            |         |
             |          v            v         |
             |      PostgreSQL   Redis GEO     |
             |      Offer State  Rider Pings   |
             |          |            |         |
             +----------+------------+---------+
                              |
                              v
                        SSE Updates
                              |
                              v
                       Customer Client
```

## Component Responsibilities

| Component | Responsibility |
|---|---|
| FastAPI | REST API, validation, authentication, and SSE |
| PostgreSQL | Persistent application data and source of truth |
| SQLAlchemy | Database access and transaction management |
| Alembic | Database schema migrations |
| Redis GEO | Rider location and nearby-rider lookup |
| Redis Queue | Dispatch job processing |
| Redis Pub/Sub | Real-time tracking notifications |
| Background Worker | Dispatch, offer expiry, and recovery |
| Razorpay | Optional payment provider |
| OpenAI API | Optional grounded support response generation |

**PostgreSQL is the source of truth.** Redis is used for low-latency location indexing, rider presence, queue processing, and tracking notifications.

The API and worker are separate processes but share the same application codebase and infrastructure.

The transactional outbox ensures that order state changes and dispatch events are recorded atomically in PostgreSQL. The worker relays these events to Redis.

If Redis or the worker becomes temporarily unavailable, the database-backed outbox and recovery mechanisms allow pending work to be retried.

---

# 3. Dispatch Concurrency and Safety

Preventing duplicate assignments and rider over-capacity is a central requirement.

## How double assignment is prevented

1. `dispatch_order()` locks the target order using PostgreSQL `SELECT ... FOR UPDATE`.
2. It checks whether an active `PENDING` or `ACCEPTED` offer already exists.
3. Before creating an offer, it locks the candidate rider's database row.
4. It counts the rider's active pending and accepted offers.
5. The count must be below the rider's configured capacity.
6. A pending offer reserves capacity immediately.
7. A PostgreSQL partial unique index prevents multiple active offers for the same order.
8. Accepting an offer locks the order, offer, and rider rows again.
9. The acceptance transaction verifies the deadline, order availability, and rider capacity before assigning the rider.

This protects the dispatch process when multiple workers or requests compete for the same order or rider.

## What happens when a rider accepts after timeout?

Offers have a 30-second acceptance deadline.

If a rider accepts after the deadline:

- The offer is marked `EXPIRED`.
- The acceptance request returns HTTP 409.
- A new dispatch event is created.
- The worker attempts to offer the order to another eligible rider.

An expired offer cannot be accepted.

## Rider capacity

Both pending and accepted offers consume capacity.

For example, a rider with capacity 2 cannot receive a third active offer while two active reservations already exist.

---

# 4. Technology Stack

| Technology | Purpose |
|---|---|
| Python 3.12 | Backend language |
| FastAPI | REST API framework |
| SQLAlchemy 2 | ORM and database access |
| PostgreSQL | Relational database |
| Alembic | Database migrations |
| Redis | GEO, presence, queues, and Pub/Sub |
| Pydantic | Configuration and request validation |
| JWT | Authentication |
| SSE | Real-time tracking |
| Razorpay | Optional payment gateway |
| OpenAI API | Optional AI support |
| Pytest | Automated testing |
| Ruff | Linting |

---

# 5. API Documentation

FastAPI automatically generates OpenAPI documentation.

Once the application is running:

| Resource | URL |
|---|---|
| Swagger UI | `/docs` |
| ReDoc | `/redoc` |
| OpenAPI JSON | `/openapi.json` |
| Liveness | `/health/live` |
| Readiness | `/health/ready` |

## Required API Contract

| Method | Endpoint | Purpose |
|---|---|---|
| POST | `/api/auth/signup` | Customer registration |
| POST | `/api/auth/login` | Login |
| POST | `/api/orders` | Create order |
| POST | `/api/orders/{id}/status` | Update order status |
| GET | `/api/orders/{id}` | Retrieve order |
| POST | `/api/orders/{id}/tracking-token` | Generate tracking token |
| GET | `/api/orders/{id}/track` | SSE tracking |
| POST | `/api/riders/{id}/location` | Update rider location |
| GET | `/api/riders/{id}/offers` | Retrieve rider offers |
| POST | `/api/riders/{id}/offers/{offerId}/accept` | Accept offer |
| POST | `/api/payments/webhook` | Mock payment webhook |
| POST | `/api/support/ask` | Customer support |

The exact route parameters and response schemas are available in `/docs`.

---

# 6. Authentication

Authentication uses JWT access tokens.

## Customer registration

`POST /api/auth/signup`

Example request:

```json
{
  "email": "customer@example.com",
  "password": "a-strong-password-123",
  "full_name": "A Customer",
  "role": "customer"
}
```

Public registration is restricted to customers to prevent privilege escalation.

Restaurant, rider, and admin accounts are created through authorized administrative functionality or the evaluation actor hook.

## Login

`POST /api/auth/login`

```json
{
  "email": "customer@example.com",
  "password": "a-strong-password-123"
}
```

The response contains:

- `access_token`
- `token_type`
- `expires_in`
- `user`

Protected endpoints require:

```http
Authorization: Bearer <access_token>
```

---

# 7. Order Management

## Create an order

`POST /api/orders`

Required header:

```http
Idempotency-Key: unique-order-request-key
```

Example:

```json
{
  "restaurant_id": "<restaurant-user-id>",
  "items": [
    {
      "name": "Tomato Burger",
      "quantity": 2,
      "unit_price_paise": 14900
    }
  ],
  "delivery_lat": 22.5726,
  "delivery_lng": 88.3639,
  "delivery_fee_paise": 3000,
  "customer_note": "Call on arrival"
}
```

All monetary values are represented as integer paise.

The API calculates the subtotal, delivery fee, surge adjustment, and final total.

The order response includes the required fields:

```json
{
  "id": "<order-id>",
  "status": "PLACED",
  "total": 32800
}
```

The actual response may include additional payment, ETA, and tracking information.

## State transitions

```text
PLACED
   |
   v
ACCEPTED
   |
   v
READY
   |
   v
PICKED_UP
   |
   v
DELIVERED
```

Cancellation is restricted to the eligible pre-assignment states implemented by the order state machine.

Restaurant acceptance requires successful payment verification.

---

# 8. Payment Integration

Two payment webhook contracts are supported.

## A. Mock evaluation payment webhook

Endpoint:

```http
POST /api/payments/webhook
```

Required header:

```http
X-Signature: t=<unix-seconds>,v1=<hex-hmac-sha256>
```

Example request:

```json
{
  "id": "evt_payment_001",
  "type": "payment.succeeded",
  "data": {
    "order_id": "<order-id>",
    "amount": 32800
  }
}
```

The signature is generated as:

```text
HMAC_SHA256(
    WEBHOOK_SECRET,
    "<timestamp>.<raw HTTP request body>"
)
```

The signature must be calculated from the exact raw HTTP body bytes.

The webhook validates:

- HMAC-SHA256 signature.
- Timestamp tolerance.
- Payment amount.
- Order association.
- Event idempotency.

The same event ID cannot be processed more than once.

The required evaluation secret is:

```env
WEBHOOK_SECRET=whsec_aiopen_r2_test
```

Keep this exact value for the evaluation environment if the automated evaluator requires it.

## B. Optional Razorpay integration

The project also supports optional Razorpay order creation and webhook verification.

Configure the following environment variables:

```env
RAZORPAY_KEY_ID=
RAZORPAY_KEY_SECRET=
RAZORPAY_WEBHOOK_SECRET=
```

Important distinctions:

- Razorpay API Key Secret authenticates API requests.
- Razorpay Webhook Secret verifies incoming Razorpay webhook events.
- The mock evaluation webhook uses its own `WEBHOOK_SECRET` and `X-Signature` contract.

These credentials and signature mechanisms must not be mixed.

Use Razorpay Test Mode for development and deployment verification. Use Live Mode only after completing the applicable Razorpay account activation and verification requirements.

---

# 9. Rider Location and Dispatch

Riders submit location updates approximately every five seconds.

## Rider location endpoint

```http
POST /api/riders/{rider_id}/location
```

Example:

```json
{
  "lat": 22.5726,
  "lng": 88.3639,
  "heading": 90,
  "speed_kmh": 22
}
```

Riders can update their own locations. Administrative access follows the configured authorization rules.

## Redis location storage

Redis GEO stores frequently changing rider coordinates.

The location ingestion process uses:

- `GEOADD` for geographic coordinates.
- `ZADD` for rider last-seen timestamps.
- Redis hashes for location information.
- Periodic PostgreSQL persistence for durable location snapshots.

A rider without a ping for 60 seconds is considered offline and must not be selected for dispatch.

## Dispatch workflow

```text
Restaurant marks order READY
            |
            v
PostgreSQL transaction
            |
            v
Transactional outbox event
            |
            v
Redis dispatch queue
            |
            v
Background worker
            |
            v
Find nearest eligible rider
            |
            v
Create 30-second offer
            |
       +----+----+
       |         |
    Accepted   Expired
       |         |
       v         v
  Assign rider  Next rider
```

The dispatch worker runs independently of HTTP request processing.

---

# 10. Real-Time Tracking

Tomato Live uses Server-Sent Events (SSE) for customer tracking.

## Generate a tracking token

The customer first calls:

```http
POST /api/orders/{id}/tracking-token
```

The response contains a short-lived tracking token.

## Connect to the tracking stream

```http
GET /api/orders/{id}/track?token=<tracking-token>
```

The stream emits `order.update` events containing available order status, rider location, and ETA information.

The current stream is finite, returning approximately 25 updates over approximately 50 seconds. Clients should reconnect using a newly generated tracking token.

The order retrieval endpoint remains the authoritative order snapshot.

---

# 11. AI-Powered Customer Support

Endpoint:

```http
POST /api/support/ask
```

Example:

```json
{
  "order_id": "<order-id>",
  "question": "Where is my order?"
}
```

Supported questions include:

- Where is my order?
- Why is my order late?

The support module retrieves actual application data through internal tools.

When an OpenAI API key is configured, the application uses a bounded Responses API tool-calling workflow to generate the response.

Without an OpenAI API key, a deterministic fallback provides grounded answers.

The response includes the order snapshot and the internal `tool_calls` used.

If the system cannot verify the cause of a delay, it reports that the reason is unknown rather than inventing an explanation.

Operations can classify delays through:

```http
POST /api/admin/ops/delays/classify
```

---

# 12. Evaluation Test Hooks

The following contracts must remain unchanged for automated evaluation.

## A. Create evaluation actors

Enable with:

```env
ENABLE_EVAL_ENDPOINTS=true
```

Endpoint:

```http
POST /api/eval/actors
```

Example:

```json
{
  "riders": 100,
  "restaurants": 1,
  "customers": 200,
  "near": {
    "lat": 22.5726,
    "lng": 88.3639
  },
  "rider_capacity": 2
}
```

Required response structure:

```json
{
  "riders": [
    {
      "id": "<rider-id>",
      "token": "<rider-token>",
      "capacity": 2
    }
  ],
  "restaurants": [
    {
      "id": "<restaurant-id>",
      "token": "<restaurant-token>"
    }
  ],
  "customers": [
    {
      "id": "<customer-id>",
      "token": "<customer-token>"
    }
  ]
}
```

Rider tokens are returned as bearer tokens, and riders are seeded online around the specified coordinates.

This endpoint is privileged test functionality. Disable it when the evaluation period ends.

## B. List rider offers

```http
GET /api/riders/{id}/offers
```

Required response structure:

```json
{
  "offers": [
    {
      "offer_id": "<offer-id>",
      "order_id": "<order-id>"
    }
  ]
}
```

## C. Mock payment webhook

```http
POST /api/payments/webhook
```

The required `X-Signature` contract is documented in the payment section.

## D. Required order response fields

Order JSON must include:

```json
{
  "id": "<order-id>",
  "status": "PLACED",
  "total": 32800
}
```

---

# 13. Local Development Setup

## Prerequisites

- Python 3.12
- PostgreSQL
- Redis
- Git

The project supports:

```text
Python >=3.12,<3.14
```

## Clone the repository

```powershell
git clone https://github.com/abhranil1113/Tomato-Live-order-dispatch-and-live-tracking-backend.git

cd Tomato-Live-order-dispatch-and-live-tracking-backend
```

## Windows PowerShell

### Step 1. Create a virtual environment

```powershell
python -m venv .venv
```

### Step 2. Activate it

```powershell
. .\.venv\Scripts\Activate.ps1
```

If PowerShell blocks script execution, use the appropriate execution policy for your environment.

### Step 3. Install dependencies

```powershell
python -m pip install --upgrade pip

python -m pip install -r requirements.txt
```

### Step 4. Configure environment variables

```powershell
Copy-Item .env.example .env
```

Edit `.env` and configure:

- PostgreSQL connection URL.
- Redis connection URL.
- JWT signing secret.
- Payment webhook secret.
- Dispatch configuration.

Never commit the actual `.env` file.

### Step 5. Apply migrations

```powershell
python -m alembic upgrade head
```

Check the current revision:

```powershell
python -m alembic current
```

### Step 6. Start the FastAPI application

Terminal 1:

```powershell
python -m uvicorn app.main:app --reload --port 8000
```

For a local-only development server, the default host is sufficient.

### Step 7. Start the background worker

Terminal 2:

```powershell
. .\.venv\Scripts\Activate.ps1

python -m app.worker
```

The API and worker must both be running.

## Local URLs

| Resource | URL |
|---|---|
| API | http://127.0.0.1:8000 |
| Swagger | http://127.0.0.1:8000/docs |
| ReDoc | http://127.0.0.1:8000/redoc |
| Liveness | http://127.0.0.1:8000/health/live |
| Readiness | http://127.0.0.1:8000/health/ready |

## Bootstrap the first admin

After migrations, run:

```powershell
$env:ADMIN_EMAIL="admin@example.com"
$env:ADMIN_PASSWORD="a-long-random-password"

python scripts/create_admin.py
```

Use a strong password and keep the credentials private.

---

# 14. Environment Variables

Configure the following values in `.env` locally or in your cloud provider's environment-variable settings.

| Variable | Purpose |
|---|---|
| `DATABASE_URL` | PostgreSQL connection URL |
| `REDIS_URL` | Redis TCP connection URL |
| `SECRET_KEY` | JWT signing secret |
| `ACCESS_TOKEN_EXPIRE_MINUTES` | JWT access-token lifetime |
| `DB_POOL_SIZE` | SQLAlchemy connection pool size |
| `DB_MAX_OVERFLOW` | Additional database connections |
| `DB_POOL_TIMEOUT` | Database pool acquisition timeout |
| `DB_POOL_RECYCLE` | Database connection recycle interval |
| `WEBHOOK_SECRET` | Mock evaluation webhook secret |
| `WEBHOOK_TOLERANCE_SECONDS` | Webhook timestamp tolerance |
| `OFFER_TTL_SECONDS` | Rider offer expiry duration |
| `DISPATCH_RADIUS_KM` | Rider search radius |
| `RIDER_OFFLINE_SECONDS` | Rider offline threshold |
| `ENABLE_EVAL_ENDPOINTS` | Enables evaluation actor endpoint |
| `RAZORPAY_KEY_ID` | Optional Razorpay API key |
| `RAZORPAY_KEY_SECRET` | Optional Razorpay API secret |
| `RAZORPAY_WEBHOOK_SECRET` | Optional Razorpay webhook secret |
| `OPENAI_API_KEY` | Optional OpenAI API key |
| `OPENAI_MODEL` | Optional OpenAI model |
| `BATCH_RADIUS_KM` | Maximum batch drop-off distance |
| `MAX_SURGE_MULTIPLIER` | Maximum surge multiplier |
| `LOCATION_DB_PERSIST_SECONDS` | Location snapshot persistence interval |

### Example configuration

The following is a template, not a production-ready secret configuration.

```env
DATABASE_URL=postgresql+psycopg://USER:PASSWORD@HOST/DATABASE?sslmode=require

REDIS_URL=rediss://default:TOKEN@HOST:6379

SECRET_KEY=REPLACE_WITH_A_STRONG_RANDOM_SECRET
ACCESS_TOKEN_EXPIRE_MINUTES=10080

DB_POOL_SIZE=2
DB_MAX_OVERFLOW=1
DB_POOL_TIMEOUT=30
DB_POOL_RECYCLE=1800

WEBHOOK_SECRET=whsec_aiopen_r2_test
WEBHOOK_TOLERANCE_SECONDS=300

OFFER_TTL_SECONDS=30
DISPATCH_RADIUS_KM=3
RIDER_OFFLINE_SECONDS=60

ENABLE_EVAL_ENDPOINTS=true

RAZORPAY_KEY_ID=
RAZORPAY_KEY_SECRET=
RAZORPAY_WEBHOOK_SECRET=

OPENAI_API_KEY=
OPENAI_MODEL=
```

Use the exact setting names defined by the application. Unknown environment variables may be ignored by the settings configuration.

**Important:** The example mock webhook secret is required by the evaluation contract. Do not replace it in the evaluation environment if the evaluator expects the specified secret.

---

# 15. Database Migrations

Alembic manages the database schema.

## Apply all migrations

```powershell
python -m alembic upgrade head
```

## Show migration history

```powershell
python -m alembic history
```

## Show current database revision

```powershell
python -m alembic current
```

## Create a new migration

```powershell
python -m alembic revision --autogenerate -m "describe_schema_change"
```

Review the generated migration before applying it.

## Apply the new migration

```powershell
python -m alembic upgrade head
```

Do not delete migration files that have already been applied or are part of the repository's migration history.

For cloud deployment, run migrations against the intended cloud database before accepting application traffic.

Use a direct PostgreSQL connection for migrations when required by your provider. Use a pooled connection for normal application traffic when supported by your database provider.

---

# 16. Testing

All development and test dependencies are installed through the single `requirements.txt` file.

## Run the test suite

```powershell
python -m pytest -q
```

## Run tests with coverage

```powershell
python -m pytest --cov=app --cov-report=term-missing
```

## Run Ruff

```powershell
python -m ruff check .
```

## Dispatch integration tests

The dispatch concurrency tests are located in:

```text
tests/integration/test_dispatch_races.py
```

**Warning: These tests are destructive.**

They call `Base.metadata.drop_all(engine)` and must only run against a disposable test database.

The test safety checks:

- Require `TEST_DATABASE_URL`.
- Never fall back to `DATABASE_URL`.
- Reject a test URL that matches the application database URL.
- Require a database name containing `test`.
- Reject database names matching `prod`, `production`, `staging`, or `live`.

Example PowerShell setup:

```powershell
$env:TEST_DATABASE_URL="postgresql+psycopg://USER:PASSWORD@localhost:5432/tomato_live_test"

python -m pytest -q -m integration
```

Do not run these tests against the cloud application database or any database containing important data.

---

# 17. Load Simulation

The project includes:

```text
scripts/simulate_load.py
```

The simulator:

1. Creates evaluation actors.
2. Creates orders.
3. Processes payment webhooks.
4. Advances eligible orders to `READY`.
5. Moves riders approximately every five seconds.
6. Exercises the dispatch and offer workflow.

Example:

```powershell
python scripts/simulate_load.py --base-url http://127.0.0.1:8000 --orders 200 --riders 100 --duration-seconds 120
```

The background worker must be running in another terminal.

The simulator currently does not independently assert all post-run assignment invariants. Use database queries or dedicated tests to verify that no order has multiple active assignments and no rider exceeds capacity.

Avoid running large simulations against services with restrictive free-tier quotas.

---

# 18. Cloud Deployment

## Recommended deployment architecture

Tomato Live uses three independently managed infrastructure components:

| Component | Provider | Deployment type |
|---|---|---|
| FastAPI backend | Render | Web Service |
| Background dispatch worker | Render | Background Worker |
| PostgreSQL | Neon | Managed PostgreSQL |
| Redis | Upstash | Managed Redis |

The API and worker share the same GitHub repository but run as separate services.

```text
                    Internet
                       |
                       v
                Render Web Service
                  FastAPI API
                       |
             +---------+---------+
             |                   |
             v                   v
          Neon DB            Upstash Redis
             ^                   ^
             |                   |
             +---------+---------+
                       |
                Render Worker
                Dispatch Worker
```

## 18.1 Prepare the repository

Create a `.python-version` file in the repository root:

```text
3.12.4
```

This pins the intended Python runtime for deployment.

Ensure:

- `requirements.txt` contains all required runtime and development dependencies.
- `.env` is included in `.gitignore`.
- `.env.example` contains placeholders, not actual credentials.
- README commands reference `requirements.txt`.
- The latest code is pushed to GitHub.

## 18.2 Host PostgreSQL using Neon

Website:

https://neon.com/

Steps:

1. Create a Neon account.
2. Create a PostgreSQL project.
3. Select a region close to your application hosting region.
4. Create or select a database and role.
5. Open the connection details.
6. Copy the pooled connection string for the application.
7. Copy the direct connection string for migrations.

The SQLAlchemy connection URL must use the psycopg driver:

```text
postgresql+psycopg://USER:PASSWORD@HOST/DATABASE?sslmode=require
```

If the provider supplies `postgresql://`, adapt the scheme to `postgresql+psycopg://` for this application.

### Run migrations against Neon

In your local PowerShell terminal, activate the virtual environment and temporarily set the direct Neon URL:

```powershell
$env:DATABASE_URL="YOUR_NEON_DIRECT_CONNECTION_URL"

python -m alembic upgrade head

python -m alembic current
```

After verifying the migration, remove the temporary override:

```powershell
Remove-Item Env:DATABASE_URL
```

Do not run destructive integration tests against this database.

## 18.3 Configure Redis using Upstash

Website:

https://console.upstash.com/

The application uses Redis GEO, queues, presence information, and Pub/Sub.

If an existing Upstash Redis database is available:

1. Open the existing database.
2. Check its status and usage limits.
3. Rotate exposed credentials.
4. Open the connection details.
5. Copy the TCP connection string.
6. Use the TLS URL beginning with `rediss://`.

Example:

```text
rediss://default:TOKEN@HOST:6379
```

**Important:** Use the Redis TCP connection rather than the REST API URL. The background worker relies on persistent Redis connections and blocking queue operations such as `BRPOP`.

A second Redis instance is not necessary if the existing Upstash database is available, correctly configured, and has sufficient capacity.

## 18.4 Deploy the FastAPI Web Service on Render

Website:

https://render.com/

Steps:

1. Create a Render account.
2. Connect GitHub.
3. Select the Tomato Live repository.
4. Choose **New Web Service**.
5. Select the repository and `main` branch.

Configure:

| Setting | Value |
|---|---|
| Name | `tomato-live-api` |
| Runtime | Python |
| Branch | `main` |
| Root Directory | Blank |
| Build Command | `pip install -r requirements.txt` |
| Start Command | `python -m uvicorn app.main:app --host 0.0.0.0 --port $PORT` |

Configure the environment variables listed in Section 14.

For the API and worker, begin with conservative database connection pool settings. Each process creates its own engine and pool, so the total number of potential connections must be considered.

Deploy the service.

Render will provide a public URL similar to:

```text
https://tomato-live-api.onrender.com
```

Use the actual URL generated by Render.

## 18.5 Deploy the background worker on Render

The worker must run as a persistent background process.

Steps:

1. Open Render Dashboard.
2. Select **New Background Worker**.
3. Select the same Tomato Live GitHub repository.
4. Choose the same branch.
5. Configure the build command:

```bash
pip install -r requirements.txt
```

6. Configure the start command:

```bash
python -m app.worker
```

7. Add the same required environment variables used by the API.
8. Deploy the worker.

Both services must share the same PostgreSQL database, Redis instance, JWT configuration, and dispatch settings.

Do not run the worker inside the FastAPI HTTP request lifecycle.

## 18.6 Configure Razorpay after deployment

Razorpay Dashboard:

https://dashboard.razorpay.com/

Steps:

1. Open Razorpay Dashboard.
2. Use Test Mode for initial deployment testing.
3. Configure your webhook URL using the actual Razorpay webhook route documented by the application.
4. Subscribe to the payment events supported by the handler.
5. Configure a separate Razorpay webhook secret.
6. Add the secret to Render as `RAZORPAY_WEBHOOK_SECRET`.

The mock evaluation webhook and Razorpay webhook are separate integrations. Preserve both contracts.

## 18.7 Verify deployment

After deploying the API, verify:

```text
https://YOUR-RENDER-URL/health/live
```

```text
https://YOUR-RENDER-URL/health/ready
```

```text
https://YOUR-RENDER-URL/docs
```

The readiness endpoint should verify the required database and Redis dependencies.

Check Render logs for both services:

- API startup and request logs.
- Background worker startup and job-processing logs.

Finally, execute a small end-to-end test:

1. Create evaluation actors.
2. Create a customer order.
3. Process its signed mock payment webhook.
4. Advance the order through restaurant acceptance and readiness.
5. Verify that the background worker creates a rider offer.
6. Accept the offer using the rider token.
7. Verify the assigned rider and order state.
8. Connect to the tracking SSE endpoint.

## Deployment Availability

For an application that must remain continuously available, select hosting plans that support always-on web services and background workers.

Free web services may sleep or have resource restrictions. A background worker also requires an appropriate paid hosting plan where free worker execution is unavailable.

Check current provider pricing, resource limits, database connection limits, and Redis quotas before choosing a plan.

The smallest deployment configuration is suitable for initial testing, not a guarantee of the full 50,000-orders-per-day target.

---

# 19. Security Considerations

- Never commit `.env` or actual credentials to GitHub.
- Use strong random JWT signing secrets.
- Rotate any credentials exposed in logs, files, or conversations.
- Keep mock and real payment webhook secrets separate.
- Verify webhook signatures using the raw request body.
- Enforce timestamp tolerance and event idempotency.
- Restrict privileged administrative operations.
- Keep the evaluation actor endpoint enabled only when required.
- Use TLS for cloud PostgreSQL and Redis connections.
- Use short-lived tracking tokens rather than exposing long-lived JWTs in URLs.
- Do not expose database credentials through API responses or logs.
- Run integration tests only against disposable databases.

---

# 20. Engineering Considerations

## Database and Redis responsibilities

PostgreSQL is responsible for durable business state:

- Orders.
- Payments.
- Riders.
- Dispatch offers.
- Outbox events.
- Persistent application records.

Redis is responsible for low-latency operational state:

- Rider geographic indexing.
- Rider presence.
- Dispatch queue.
- Tracking Pub/Sub.
- Rate limiting.

Redis must not become the sole source of truth for order assignment or payment status.

## Scaling

For higher throughput:

- Scale API and worker processes independently.
- Tune SQLAlchemy connection pools according to the database's connection limits.
- Monitor PostgreSQL query performance and lock contention.
- Monitor Redis memory, command latency, and connection usage.
- Keep rider location writes in Redis and persist durable snapshots at a controlled interval.
- Use the transactional outbox and recovery mechanisms to avoid losing dispatch work.
- Measure dispatch throughput and assignment invariants under concurrent load.

## ETA

The current ETA calculation uses a deterministic approximation based on available location data.

For production-grade ETA accuracy, integrate a routing and traffic provider.

## Payments and refunds

The mock payment webhook supports the evaluation contract.

For real payments, implement and verify the provider-specific payment lifecycle. Real customer refunds require a separate refund workflow and verified provider refund events.

---

## Project Repository

GitHub:

https://github.com/abhranil1113/Tomato-Live-order-dispatch-and-live-tracking-backend

## License

Add the appropriate license information if the repository is distributed publicly.
