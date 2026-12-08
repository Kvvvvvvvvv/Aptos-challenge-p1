# Aptos P1: Omnichannel Inventory Reservation and Allocation

This repository contains the first four implementation phases of the Aptos Intern Hiring Coding Assessment: PostgreSQL-backed inventory, durable reservation holds, checkout saga with mock payment and recovery, and bounded allocation optimization.

## Architecture and source of truth

- Django REST Framework serves the API. OpenAPI is at `/api/schema/`; Swagger UI is at `/api/docs/`.
- PostgreSQL is authoritative for inventory, reservations, checkout sagas, payment intents, orders, idempotency, audit, mock-provider outcomes, and the task outbox. Inventory changes and their movement records commit together.
- Redis is a Celery broker only. Inventory locking and reservation state do not depend on Redis keys or process-local locks.
- Both Django replicas use the same PostgreSQL database and Redis broker. A migration service runs after PostgreSQL becomes healthy and before the API and worker services start.
- Celery Beat publishes pending PostgreSQL outbox rows and schedules reservation expiry and checkout saga recovery. Default and recovery queue workers are separate.

## Reservation lifecycle

`POST /api/reservations/` commits a `PENDING` reservation, request lines, its stable `202 Accepted` response, a lifecycle audit record, and an outbox event in one transaction. The worker plans against a PostgreSQL snapshot without locks, then locks only selected stock rows in deterministic order, revalidates capacities and active flags, and retries planning a bounded number of times if the snapshot is stale. Stock movements, allocations, persisted explanation, and the five-minute active hold commit together. The initial 202 response is replayed unchanged; clients poll the status URL for current state and allocations.

The allocator minimizes shipment/node count first and summed Haversine distance second, with a nearest-node-per-SKU greedy baseline and bounded branch-and-bound search. It reports explored states, elapsed optimizer time, proof/termination status, and whether the returned assignment fell back to greedy. Distance is unavailable when customer or candidate node coordinates are missing; no distance is inferred in live requests. Search limits are `ALLOCATION_MAX_STATES` and `ALLOCATION_MAX_SECONDS` (defaults 50,000 and 0.1 seconds), with `ALLOCATION_COMMIT_RETRIES` defaulting to 3.

Cancellation and expiry release every allocation atomically through the inventory service. Checkout atomically changes an unexpired `ACTIVE` reservation to `CHECKOUT_PENDING`, which is excluded from cancellation and expiry. A confirmed payment converts reserved units to sold units and creates an order. A confirmed decline releases held units and marks the reservation `COMPENSATED`. Unknown payment outcomes keep inventory reserved until reconciliation or manual review.

Idempotency records are scoped by client, method, route, and key. Canonical request hashes reject a changed body with `409`; a matching request returns the saved response. The PostgreSQL unique constraint serializes concurrent requests across replicas. Reservation lifecycle events are persisted in `reservation_audit_event`.

## Checkout and payment

`POST /api/checkout/` requires an idempotency key and an `X-Client-ID` matching the reservation's `customer_id`. It creates one checkout saga and payment intent per reservation and returns a stable `202` response. `GET /api/checkout/{checkout_id}/` exposes saga and payment status. Provider calls run outside checkout transactions and use a stable provider idempotency key. The mock returns success 80% of the time, decline 15%, and an initially unknown result 5% of the time. Its provider-side test ledger is persisted in PostgreSQL; no payment credentials are stored.

Successful payments confirm the existing reservation allocations and create one order atomically. Declines trigger idempotent compensation. Unknown results retain stock and are reconciled with exponential backoff; after the configured retry limit the saga enters `MANUAL_REVIEW` without releasing inventory. Checkout prices use the reservation's stored unit-price snapshots, converted from minor currency units; mixed-currency reservations are rejected.

## API

- `GET /health/` — readiness check for PostgreSQL and Redis.
- `GET /api/inventory/` and `GET /api/inventory/{id}/` — read stock; list can filter by `sku_code` and `fulfilment_node_code`.
- `POST /api/reservations/` — asynchronous reservation creation. Requires `Idempotency-Key`; request fields are `customer_id`, `items[{sku_code, quantity}]`, optional `fulfilment_preferences.node_ids`, and optional `customer_location:{latitude,longitude}` for Haversine distance scoring.
- `GET /api/reservations/{id}/` — reservation state, requested quantities, node allocations, timestamps, and remaining seconds for an active hold.
- `GET /api/reservations/` — paginated listing; supports `status`, `customer_id`, `created_after`, `created_before`, `ordering`, `page`, and `page_size`.
- `POST /api/reservations/{id}/cancel/` — idempotent cancellation of an active reservation. Requires `Idempotency-Key`.
- `POST /api/checkout/` — starts one checkout saga. Requires `Idempotency-Key` and matching `X-Client-ID`.
- `GET /api/checkout/{checkout_id}/` — returns saga, payment, order, and failure status.
- `GET /api/orders/{order_id}/allocation-explanation/` — persisted allocation reasoning, requiring the matching `X-Client-ID`.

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

The HTTP integration tests submit duplicate create/cancel requests and race checkout across both replicas, then inspect shared saga, reservation, and inventory state. PostgreSQL concurrency tests are skipped on SQLite; skipped tests do not verify row-lock safety.

Run deterministic allocation benchmarks with:

```powershell
.\.venv\Scripts\python.exe harness\allocation_benchmarks\run_benchmarks.py
```

The fixed seed covers 25 synthetic cases across 1, 5, 10, 25, and 50 SKUs and five capacity distributions. Actual metrics are checked in at `harness/allocation_benchmarks/benchmark_results.json`; benchmark distances are synthetic inputs, not live route data.

## Project map

```text
backend/       Django settings, domain apps, service layer, migrations, and tests
frontend/      React and Vite starter
harness/       Load, fault, invariant, and allocation benchmark scaffolding
docs/          Architecture, schema, consistency, failure, and API notes
docker/        Backend and frontend container definitions
```

Production payment-provider integration, authentication, and operator tooling for manual review remain future work. The deterministic test provider is not a production payment integration.
