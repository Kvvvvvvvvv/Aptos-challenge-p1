# Aptos P1: Omnichannel Inventory Reservation and Allocation

A modular Django application for reserving stock across warehouses and store backrooms, managing reservation expiry, running a persisted checkout saga with a mock payment provider, and explaining fulfilment allocations. PostgreSQL is the source of truth. Redis carries Celery messages; it is not used to store authoritative stock.

## Implemented scope

- PostgreSQL-backed inventory, reservation, allocation, order, payment, audit, idempotency, saga, and outbox models with migrations and database constraints.
- Transactional inventory services for reservation, release, sale confirmation, and adjustment.
- Asynchronous reservation creation, cancellation, five-minute expiry, and durable worker requeue.
- Checkout with persisted saga transitions, mock provider idempotency, decline compensation, UNKNOWN reconciliation, and manual-review state.
- Greedy allocation baseline plus bounded branch-and-bound optimization, with persisted allocation explanations and proof/termination flags.
- Two API replicas, separate Celery queues, PostgreSQL-backed invariant checks, synthetic workload/replay tooling, SIGKILL runner, and allocation benchmarks.

The React frontend is a starter shell. Authentication/tenant identity, production payment integration, operator tooling for manual review, and real route-distance data are not implemented. Phase 5 load, replay, Docker crash, and real-time expiry scenarios have not been run in the checked-in evidence; see [the final evaluation report](docs/final-evaluation-report.md) for actual results and gaps.

## Architecture

The deployment is a modular monolith: both Django replicas and the Celery workers share one PostgreSQL database and one Redis broker. PostgreSQL row locks and constraints protect inventory across replicas. Celery receives at-least-once tasks from a PostgreSQL outbox and resumes work from persisted reservation/saga state. There are no Kafka or RabbitMQ dependencies and no domain microservices.

| Django app | Responsibility |
|---|---|
| `inventory` | Fulfilment nodes, SKUs, inventory counters, movements, safety stock, and transactional stock services. |
| `reservations` | Reservation requests, item allocations, lifecycle states, cancellation, expiry, and reservation worker tasks. |
| `checkout` | Persisted saga state, transitions, leases, retry scheduling, and compensation orchestration. |
| `payments` | Payment intent plus mock provider adapter and its PostgreSQL idempotency ledger. |
| `orders` | Confirmed customer orders and immutable order lines. |
| `allocation` | Pure greedy baseline and bounded node-set optimizer. |
| `idempotency` | Request keys, canonical request hashes, saved responses, and transactional outbox. |
| `audit` | Reservation lifecycle audit events. |

`common` contains small shared helpers; `config` contains Django/Celery configuration. `harness` contains repeatable synthetic inputs, real-API workload/replay scenarios, invariant checks, crash tooling, and benchmarks.

## Prerequisites

- Docker Desktop with Docker Compose v2 and a running Linux container engine.
- For local Python tests or host-run crash injection: Python 3.12.
- For running the frontend outside Compose: Node.js 20 or newer.

## Configure and start

From the repository root in PowerShell:

```powershell
Copy-Item .env.example .env
```

Edit `.env` and replace `DJANGO_SECRET_KEY` and `POSTGRES_PASSWORD` with local values. Do not commit `.env`.

```powershell
docker compose up --build -d
docker compose ps
```

The `migrate` one-shot service waits for healthy PostgreSQL and applies migrations before the API and workers start. The frontend is at `http://localhost:5173`; Django replicas are at `http://localhost:8001` and `http://localhost:8002`. Readiness at `http://localhost:8001/health/` checks both PostgreSQL and Redis. OpenAPI and Swagger UI are at `/api/schema/` and `/api/docs/` on either replica.

The Compose PostgreSQL port is bound to `127.0.0.1:5432` for host-run test and crash tooling. It is not published on external interfaces.

## Seed assessment inventory

Use the deterministic assessment dataset (5 warehouses, 200 stores, 50 SKUs, 1,200 aggregate units per SKU, and synthetic customer coordinates):

```powershell
docker compose exec backend-1 python manage.py seed_assessment_dataset
```

It refuses to silently overwrite differing stock. To reset a disposable local assessment database, first set `HARNESS_ALLOW_RESET=1` in `.env`, then run:

```powershell
docker compose exec backend-1 python manage.py seed_assessment_dataset --reset
```

The command also requires development settings, a local database host, and an interactive confirmation containing the configured database name. Reset flushes all database rows, including reservations, orders, and audit data. The older `seed_inventory` command remains available for a different fixture: 100 units per node/SKU rather than 1,200 aggregate units per SKU.

## API quick start

All write endpoints require `Idempotency-Key`. The assessment API uses `X-Client-ID` as an unauthenticated client scope; it is not a substitute for production authentication.

```powershell
$body = '{"customer_id":"customer-001","items":[{"sku_code":"SKU-0001","quantity":1}]}'
Invoke-RestMethod -Method Post -Uri http://localhost:8001/api/reservations/ `
  -Headers @{ 'Idempotency-Key'='reservation-001'; 'X-Client-ID'='customer-001' } `
  -ContentType 'application/json' -Body $body
```

The response is `202 Accepted` with a reservation ID and status URL. Poll `GET /api/reservations/{id}/` until it is `ACTIVE` or `REJECTED`. Then start checkout with `POST /api/checkout/` and body `{"reservation_id":"<reservation-id>"}`, an idempotency key, and the matching `X-Client-ID`. Poll the returned status URL. Reservation cancellation is `POST /api/reservations/{id}/cancel/` with an idempotency key.

## Tests and verification

### Fast suite (SQLite)

SQLite is suitable for ordinary service/API unit tests, but it does not implement PostgreSQL row-lock semantics.

```powershell
cd backend
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
$env:DJANGO_SETTINGS_MODULE = 'config.settings.testing_sqlite'
python -m pytest -q
```

### PostgreSQL concurrency and two-replica API tests

Start the stack, seed the assessment dataset, then run PostgreSQL-only lock tests:

```powershell
docker compose up -d --build
docker compose exec backend-1 python manage.py seed_assessment_dataset
docker compose run --rm backend-1 pytest -q tests/concurrency
docker compose exec backend-1 pytest -q tests/integration/test_replica_http.py
```

These tests require a working Docker engine and PostgreSQL. The first group exercises row locks and worker leases; the second sends requests to both API replicas.

### Harness commands

The following commands run from the Compose backend, use the shared database and API services, and write JSON/Markdown records under `harness/reports/`:

```powershell
docker compose exec backend-1 python /harness/run.py invariants
docker compose exec backend-1 python /harness/run.py workload --attempts 5000 --concurrency 100
docker compose exec backend-1 python /harness/run.py idempotency --count 500 --concurrency 50
docker compose exec backend-1 python /harness/run.py expiry --seconds 360
docker compose exec backend-1 python /harness/run.py allocation
```

The checkout workload alternates requests across both replicas and reports total attempts separately from worker-pool concurrency. Unknown payment outcomes are polled through reconciliation; a timeout or unresolved UNKNOWN is reported as inconclusive. Allocation benchmarks use deterministic synthetic data and can report a bounded search without an optimality proof.

Run an actual replica SIGKILL from the repository host (Docker CLI access is required). The local PostgreSQL port is exposed only on loopback. In PowerShell:

```powershell
$env:POSTGRES_HOST = 'localhost'
.\.venv\Scripts\python.exe harness\run.py crash --target backend-1 --attempts 1000 --concurrency 100
Remove-Item Env:POSTGRES_HOST
```

If using a virtual environment under `backend\.venv`, adjust the Python executable path. A Django API replica kill verifies API failover; it does not kill a Celery worker. Worker crash windows are covered by deterministic recovery tests but still need runtime worker-crash instrumentation for a real SIGKILL test.

## Project layout

```text
backend/       Django settings, modular domain apps, migrations, and tests
frontend/      React + Vite starter
harness/       Synthetic data, API load/replay, fault, invariant, and optimizer tools
docs/          Architecture, data model, consistency, failure, design, and evaluation docs
docker/        Backend and frontend images
docker-compose.yml
```

## Troubleshooting

- **Docker named pipe/engine unavailable:** start Docker Desktop and wait for the Linux engine before running any Compose command. `docker compose config` validates YAML but does not start services.
- **API health is 503:** inspect `docker compose logs postgres redis backend-1 backend-2`; readiness requires both database and broker.
- **Reservation remains pending:** check the outbox publisher and default Celery worker logs with `docker compose logs celery-beat celery-worker`.
- **Stock fixture mismatch:** use a fresh disposable database or the guarded `--reset` flow; do not reset a database containing data you need.
- **Concurrency tests skip:** ensure they are run with Compose PostgreSQL, not `config.settings.testing_sqlite`.
- **Harness marks a run inconclusive:** inspect its JSON/Markdown report for unresolved payment state, timeouts, missing API work, or an optimizer search limit.

## Known limitations

- No user authentication, production-grade client scoping, or operator dashboard.
- Production deployment still needs a strong secret and an explicit HTTPS/HSTS policy or documented enforcement at the TLS-terminating proxy.
- Payment uses a local assessment mock, not a real payment provider.
- No real shipping API or geocoded route data; distance uses the Haversine metric only when coordinates are supplied.
- Branch-and-bound is bounded by state/time limits; the result reports when optimality is unproven.
- k6 scripts and completed 5,000-request, 500-replay, six-minute expiry, PostgreSQL concurrency, and real SIGKILL evidence are not included as passing results. See [the evaluation report](docs/final-evaluation-report.md).
