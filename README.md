# Aptos P1: Omnichannel Inventory Reservation and Allocation

This repository contains the first two implementation phases of the Aptos Intern Hiring Coding Assessment: PostgreSQL-backed inventory operations and a reservation lifecycle with durable idempotency, cancellation, automatic expiry, and audit events. Checkout/payment processing and allocation optimization are not implemented.

## Architecture and source of truth

- Django REST Framework serves the API. OpenAPI is at `/api/schema/`; Swagger UI is at `/api/docs/`.
- PostgreSQL is authoritative for inventory, reservations, idempotency, lifecycle audit, and the task outbox. Inventory changes and their movement records commit together.
- Redis is a Celery broker only. Inventory locking and reservation state do not depend on Redis keys or process-local locks.
- Both Django replicas use the same PostgreSQL database and Redis broker. A migration service runs after PostgreSQL becomes healthy and before the API and worker services start.
- Celery Beat publishes pending PostgreSQL outbox rows and scans for due reservation expiries. Default and recovery queue workers are separate; checkout saga recovery is future work.

## Reservation lifecycle

`POST /api/reservations/` commits a `PENDING` reservation, request lines, its stable `202 Accepted` response, a lifecycle audit record, and an outbox event in one transaction. The worker locks the reservation and candidate inventory rows, allocates all requested quantities across active nodes or rejects the whole request, writes movements/allocations, then activates the hold for exactly five minutes. The initial 202 response is replayed unchanged; clients poll the status URL for current state and allocations.

Cancellation and expiry release every allocation atomically through the inventory service. The cancellation endpoint requires an idempotency key. The expiry scanner selects due `ACTIVE` reservations with `FOR UPDATE SKIP LOCKED`; the release operation rechecks state and the database clock while holding the reservation lock. `CHECKOUT_PENDING` is an implemented ownership transition for future Phase 3 work and is excluded from cancellation and expiry.

Idempotency records are scoped by client, method, route, and key. Canonical request hashes reject a changed body with `409`; a matching request returns the saved response. The PostgreSQL unique constraint serializes concurrent requests across replicas. Reservation lifecycle events are persisted in `reservation_audit_event`.

## API

- `GET /health/` — readiness check for PostgreSQL and Redis.
- `GET /api/inventory/` and `GET /api/inventory/{id}/` — read stock; list can filter by `sku_code` and `fulfilment_node_code`.
- `POST /api/reservations/` — asynchronous reservation creation. Requires `Idempotency-Key`; request fields are `customer_id`, `items[{sku_code, quantity}]`, and optional `fulfilment_preferences.node_ids`.
- `GET /api/reservations/{id}/` — reservation state, requested quantities, node allocations, timestamps, and remaining seconds for an active hold.
- `GET /api/reservations/` — paginated listing; supports `status`, `customer_id`, `created_after`, `created_before`, `ordering`, `page`, and `page_size`.
- `POST /api/reservations/{id}/cancel/` — idempotent cancellation of an active reservation. Requires `Idempotency-Key`.

An accepted create response looks like:

```json
{
  "id": "c2211ff4-5d7d-4a13-93d0-ea20bdf41352",
  "status": "PENDING",
  "status_url": "/api/reservations/c2211ff4-5d7d-4a13-93d0-ea20bdf41352/"
}
```

Unauthenticated assessment clients may identify their idempotency scope with `X-Client-ID`; otherwise they share the `anonymous` scope. Authentication and tenant authorization are not implemented.

## Run with Docker Compose

Prerequisite: Docker Desktop with Compose v2.

```powershell
Copy-Item .env.example .env
# Replace the Django secret and PostgreSQL password placeholders in .env.
docker compose up --build
```

The frontend is at `http://localhost:5173`; API replicas are at `http://localhost:8001` and `http://localhost:8002`. PostgreSQL, Redis, both APIs, both Celery workers, and the frontend have container health checks. The one-shot migration service must finish before APIs/workers start.

Load the repeatable assessment inventory before trying the API or the HTTP cross-replica test:

```powershell
docker compose exec backend-1 python manage.py seed_inventory
```

The seed command defaults to 5 warehouses, 200 stores, 50 SKUs, 100 units, and 5 safety units per node/SKU. Existing stock quantities are preserved. Options: `--warehouses`, `--stores`, `--skus`, `--stock`, and `--safety-stock`.

Stop the stack with `docker compose down`. Add `-v` only when you intend to remove PostgreSQL and Redis data.

## Tests

Fast non-concurrency tests can use SQLite:

```powershell
cd backend
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
$env:DJANGO_SETTINGS_MODULE = "config.settings.testing_sqlite"
pytest -q
```

Run row-lock, idempotency race, and expiry-worker concurrency tests against PostgreSQL:

```powershell
docker compose up -d postgres redis
docker compose run --rm backend-1 pytest -q tests/concurrency
```

Run tests through both live API replicas (after starting the complete stack and seeding):

```powershell
docker compose up -d --build
docker compose exec backend-1 pytest -q tests/integration/test_replica_http.py
```

The HTTP integration test submits duplicate create and cancel requests through both replicas, then checks the shared reservation and inventory state. PostgreSQL concurrency tests are skipped on SQLite; skipped tests do not verify row-lock safety.

## Project map

```text
backend/       Django settings, domain apps, service layer, migrations, and tests
frontend/      React and Vite starter
harness/       Load, fault, invariant, and allocation benchmark scaffolding
docs/          Architecture, schema, consistency, failure, and API notes
docker/        Backend and frontend container definitions
```

Checkout, payments, allocation optimization, authentication, and saga compensation/recovery remain outside Phases 1 and 2.
