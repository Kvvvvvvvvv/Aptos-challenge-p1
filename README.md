# Aptos P1: Omnichannel Inventory Reservation and Allocation

> Reserve stock across warehouses and store backrooms without overselling, survive crashes and retries, and explain every fulfilment decision.

A modular Django application with a PostgreSQL source of truth, a persisted checkout saga, and an explainable allocation engine. Redis only carries Celery messages and never holds authoritative stock.

**Stack:** Django · PostgreSQL · Celery · Redis · React + Vite · Docker Compose

## At a glance

| | |
|---|---|
| **Problem** | Many channels compete for the same units of stock. Reservations expire, payments fail or time out, and processes crash mid-operation. |
| **Approach** | Row-level locking and constraints in PostgreSQL, a transactional outbox, idempotent writes, and a saga whose every transition is persisted. |
| **Topology** | Modular monolith: 2 API replicas, separate Celery queues, 1 PostgreSQL, 1 Redis. No Kafka, RabbitMQ, or domain microservices. |
| **Scale of the assessment dataset** | 5 warehouses, 200 stores, 50 SKUs, 1,200 aggregate units per SKU. |

## Architecture

Both Django replicas and the Celery workers share one PostgreSQL database and one Redis broker. Celery receives at-least-once tasks from the PostgreSQL outbox and resumes from persisted state, so task handlers are written to be safe to run more than once.

```mermaid
flowchart LR
    Client --> B1[Django replica 1]
    Client --> B2[Django replica 2]
    B1 --> PG[(PostgreSQL<br/>source of truth)]
    B2 --> PG
    PG -- outbox --> Beat[Outbox publisher]
    Beat --> R[(Redis<br/>message broker only)]
    R --> W[Celery workers<br/>separate queues]
    W --> PG
```

| Django app | Responsibility |
|---|---|
| `inventory` | Fulfilment nodes, SKUs, inventory counters, movements, safety stock, and transactional stock services |
| `reservations` | Reservation requests, item allocations, lifecycle states, cancellation, expiry, and worker tasks |
| `checkout` | Persisted saga state, transitions, leases, retry scheduling, and compensation orchestration |
| `payments` | Payment intent, mock provider adapter, and its PostgreSQL idempotency ledger |
| `orders` | Confirmed customer orders and immutable order lines |
| `allocation` | Pure greedy baseline and bounded node-set optimizer |
| `idempotency` | Request keys, canonical request hashes, saved responses, and transactional outbox |
| `audit` | Reservation lifecycle audit events |

`common` holds small shared helpers and `config` holds Django and Celery configuration. `harness` holds synthetic inputs, real-API workload and replay scenarios, invariant checks, crash tooling, and benchmarks.

## How a request flows

```mermaid
sequenceDiagram
    participant C as Client
    participant A as API replica
    participant P as PostgreSQL
    participant W as Celery worker
    participant M as Mock payment provider

    C->>A: POST /api/reservations/ (Idempotency-Key)
    A->>P: Save request + outbox row (one transaction)
    A-->>C: 202 Accepted + status URL
    P-->>W: Outbox task delivered via Redis
    W->>P: Allocate and lock stock
    C->>A: GET /api/reservations/{id}/
    A-->>C: ACTIVE or REJECTED
    C->>A: POST /api/checkout/ (reservation_id)
    A->>P: Create persisted saga
    W->>M: Charge (provider idempotency key)
    M-->>W: Approved / Declined / UNKNOWN
    W->>P: Confirm sale, or compensate, or reconcile
```

Diagram is simplified for readability. See `docs/` for the full state and failure models.

## Allocation engine

Two strategies run over the same inputs:

- **Greedy baseline:** fast and deterministic. It is the fallback and the comparison point.
- **Bounded branch-and-bound:** searches node sets for a better fulfilment plan under state and time limits.

Every result stores an explanation plus flags that say whether the search finished and whether optimality was **proven**. When the bound is hit, the result says so instead of claiming to be optimal.

Distance uses the Haversine metric, and only when coordinates are supplied. No shipping API or geocoded routes are involved.

## Quick start

Run from the repository root in PowerShell. You need Docker Desktop with Compose v2 and a running Linux container engine.

**1. Create your environment file**

```powershell
Copy-Item .env.example .env
```

Edit `.env` and replace `DJANGO_SECRET_KEY` and `POSTGRES_PASSWORD` with local values. Do not commit `.env`.

**2. Build and start**

```powershell
docker compose up --build -d
docker compose ps
```

The `migrate` one-shot service waits for a healthy PostgreSQL and applies migrations before the API and workers start.

**3. Seed data and make a first call**

```powershell
docker compose exec backend-1 python manage.py seed_assessment_dataset
```

Then follow the example under [API reference](#api-reference).

| Service | URL |
|---|---|
| Frontend | http://localhost:5173 |
| API replica 1 | http://localhost:8001 |
| API replica 2 | http://localhost:8002 |
| Readiness (checks PostgreSQL and Redis) | http://localhost:8001/health/ |
| OpenAPI schema | `/api/schema/` on either replica |
| Swagger UI | `/api/docs/` on either replica |

PostgreSQL is bound to `127.0.0.1:5432` for host-run test and crash tooling. It is not published on external interfaces.

Running the frontend outside Compose needs Node.js 20 or newer. Local Python tests and host-run crash injection need Python 3.12.

## Seed the assessment dataset

```powershell
docker compose exec backend-1 python manage.py seed_assessment_dataset
```

The dataset is deterministic: 5 warehouses, 200 stores, 50 SKUs, 1,200 aggregate units per SKU, and synthetic customer coordinates. The command refuses to silently overwrite differing stock.

The older `seed_inventory` command remains for a different fixture: 100 units per node/SKU.

### Resetting a disposable database

> **Warning:** reset flushes **all** database rows, including reservations, orders, and audit data. Use it only on a throwaway local database.

1. Set `HARNESS_ALLOW_RESET=1` in `.env`.
2. Run:

```powershell
docker compose exec backend-1 python manage.py seed_assessment_dataset --reset
```

It also requires development settings, a local database host, and an interactive confirmation containing the configured database name.

## API reference

All write endpoints require an `Idempotency-Key` header. The assessment API uses `X-Client-ID` as an unauthenticated client scope. It is **not** a substitute for production authentication.

| Method and path | Purpose | Notes |
|---|---|---|
| `POST /api/reservations/` | Create a reservation | Returns `202 Accepted` with a reservation ID and status URL |
| `GET /api/reservations/{id}/` | Poll reservation | Wait for `ACTIVE` or `REJECTED` |
| `POST /api/reservations/{id}/cancel/` | Cancel a reservation | Needs an idempotency key |
| `POST /api/checkout/` | Start checkout | Body: `{"reservation_id":"<id>"}`. Needs an idempotency key and the matching `X-Client-ID` |
| Checkout status URL | Poll checkout | URL is returned by `POST /api/checkout/` |
| `GET /health/` | Readiness | Checks PostgreSQL and Redis |

### Example: create a reservation

```powershell
$body = '{"customer_id":"customer-001","items":[{"sku_code":"SKU-0001","quantity":1}]}'
Invoke-RestMethod -Method Post -Uri http://localhost:8001/api/reservations/ `
  -Headers @{ 'Idempotency-Key'='reservation-001'; 'X-Client-ID'='customer-001' } `
  -ContentType 'application/json' -Body $body
```

Re-sending the same request with the same `Idempotency-Key` returns the saved response instead of reserving again.

## Project layout

```text
backend/       Django settings, modular domain apps, migrations, and tests
frontend/      React + Vite starter
harness/       Synthetic data, API load/replay, fault, invariant, and optimizer tools
docs/          Architecture, data model, consistency, failure, design, and evaluation docs
docker/        Backend and frontend images
docker-compose.yml
```

## Documentation

| Document | Contents |
|---|---|
| [Final evaluation report](docs/final-evaluation-report.md) | Actual results, gaps, and open items |
| `docs/` | Architecture, data model, consistency, failure, and design notes |
| `/api/docs/` | Interactive Swagger UI on either replica |
| `/api/schema/` | OpenAPI schema |
