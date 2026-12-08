# Aptos P1: Omnichannel Inventory Reservation and Allocation

Backend-first implementation for the Aptos Intern Hiring Coding Assessment. Phase 1 provides the inventory and reservation schema, transactional stock operations, a small reservation API, and a PostgreSQL concurrency test. Checkout, payment processing, and allocation optimization remain future work.

## Architecture and source of truth

- Django REST Framework serves the API; `drf-spectacular` exposes OpenAPI at `/api/schema/` and Swagger UI at `/api/docs/`.
- PostgreSQL is the authoritative store for inventory, reservations, idempotency records, and the task outbox. Inventory transitions update counters and append a movement in one database transaction.
- Redis is used as the Celery broker only. It is not used to store authoritative stock or coordinate inventory locks.
- The two Django containers connect to the same PostgreSQL and Redis services. PostgreSQL `SELECT FOR UPDATE` locks candidate inventory rows in a stable order; this strategy requires PostgreSQL and does not provide row-lock guarantees under SQLite.
- A database outbox publisher dispatches reservation holds to Celery. The recovery worker listens on a separate `recovery` queue; recovery workflows are not implemented.

## Phase 1 data model

The Django apps are split by domain. `inventory` contains fulfilment nodes, SKUs, inventory counters, and movement history. `reservations` contains reservation requests, items, and node allocations. `idempotency` stores request keys and durable Celery outbox events. The other domain apps are present as future boundaries and do not yet contain Phase 1 workflows.

Inventory has a unique `(fulfilment_node, sku)` pair, nonnegative quantity constraints, and the database check `sold_qty + reserved_qty + available_qty = initial_qty`. The database also protects `safety_stock_qty <= available_qty`; reservations can use only `available_qty - safety_stock_qty`. Reservation holds are all-or-nothing across requested SKUs and can split across active nodes. Holds expire five minutes after creation. Repeated reserve, release, sale confirmation, and adjustment operations use stable movement keys to avoid applying the same change twice.

These mechanisms are implementation foundations, not a claim of crash recovery or tested multi-replica production readiness. In particular, run the PostgreSQL concurrency suite before relying on row-lock behaviour in deployment.

## API

- `GET /api/inventory/` — list inventory with SKU and node details.
- `GET /api/inventory/{id}/` — retrieve one inventory row.
- `POST /api/reservations/` — create an asynchronous reservation request; requires `Idempotency-Key`, returns `202 Accepted` and a status URL.
- `GET /api/reservations/{id}/` — retrieve reservation status and any stock allocations.
- `GET /health/` — process health endpoint.

Anonymous clients can optionally scope idempotency keys with `X-Client-ID`; otherwise they share the `anonymous` scope. Reusing a key with a different canonical request returns `409 Conflict`.

## Run with Docker Compose

Prerequisite: Docker Desktop with Compose v2.

```powershell
Copy-Item .env.example .env
# Replace the Django secret and PostgreSQL password placeholders in .env.
docker compose up --build
```

Compose waits for PostgreSQL health, runs migrations once, and then starts both API replicas, Celery workers, beat, and the Vite frontend. The APIs are at `http://localhost:8001` and `http://localhost:8002`; the frontend is at `http://localhost:5173`.

To stop the stack, run `docker compose down`. Add `-v` only when you intend to delete local PostgreSQL and Redis data.

To load repeatable sample inventory after startup:

```powershell
docker compose exec backend-1 python manage.py seed_inventory
```

The command defaults to 5 warehouses, 200 store backrooms, 50 SKUs, 100 initial units, and 5 safety units per node/SKU. Options include `--warehouses`, `--stores`, `--skus`, `--stock`, and `--safety-stock`. Existing inventory quantities are preserved.

## Tests

Run non-concurrency service/API tests in the local Python environment:

```powershell
cd backend
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
$env:DJANGO_SETTINGS_MODULE = "config.settings.testing_sqlite"
pytest
```

SQLite is only for the fast non-concurrency tests. Run the complete suite, including PostgreSQL row-lock integration tests, against the Compose database:

```powershell
docker compose up -d postgres redis
docker compose run --rm backend-1 pytest
```

The PostgreSQL tests are marked to skip when a non-PostgreSQL database is configured. A skipped concurrency test is not evidence that concurrent reservations are safe.

## Project map

```text
backend/       Django settings, domain apps, service layer, and tests
frontend/      React and Vite starter
harness/       Load, fault, invariant, and allocation benchmark scaffolding
docs/          Architecture and design documents
docker/        Backend and frontend container definitions
```

See `docs/` for the architecture, database, consistency, failure handling, and API design documents. Migrations describe the schema in the repository; checkout, payments, saga recovery, and allocation optimization are not implemented in this phase.
