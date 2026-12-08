# Verification harness

The harness contains reproducible assessment input generation, real HTTP workload and idempotency replay scenarios, database invariant sampling, an API replica SIGKILL runner, and deterministic allocation benchmarks. It does not make Redis authoritative for inventory. Harness code is evidence tooling; it does not prove a scenario passed until the command is executed and the generated report is inspected.

## Assessment fixture

`backend/apps/inventory/management/commands/seed_assessment_dataset.py` uses `generators/assessment_dataset.py` to create five warehouses, 200 stores, 50 SKUs, 1,200 aggregate initial units per SKU, safety stock, and deterministic synthetic customer coordinates. Seed with:

```powershell
docker compose exec backend-1 python manage.py seed_assessment_dataset
```

Reset is intentionally guarded by `DEBUG`, a local database host, `HARNESS_ALLOW_RESET=1`, and an exact interactive database-name confirmation. The dataset generator itself is pure and repeatable for a given seed.

## Running scenarios

From the repository root after `docker compose up --build -d` and seeding:

```powershell
docker compose exec backend-1 python /harness/run.py invariants
docker compose exec backend-1 python /harness/run.py workload --attempts 5000 --concurrency 100
docker compose exec backend-1 python /harness/run.py idempotency --count 500 --concurrency 50
docker compose exec backend-1 python /harness/run.py expiry --seconds 360
docker compose exec backend-1 python /harness/run.py allocation
```

The `workload` command sends actual reservation and checkout HTTP requests to both API replicas, tracks request latencies and response codes, samples database invariants, and outputs per-replica counts. The `idempotency` command sends stable-key randomized requests, replays through the other replica, races duplicate replays, changes a payload under an existing key, and checks persisted side-effect counts. `expiry` waits at least 360 seconds; it keeps the checkout-owned reservation distinct from the untouched active hold.

Run crash injection from the repository host because it invokes the Docker CLI. Set the database host to the Compose loopback port before starting Django:

```powershell
$env:POSTGRES_HOST = 'localhost'
.\.venv\Scripts\python.exe harness\run.py crash --target backend-1 --attempts 1000 --concurrency 100
Remove-Item Env:POSTGRES_HOST
```

Only `backend-1` or `backend-2` can be targeted. The runner checks service labels before issuing `docker compose kill --signal SIGKILL`, checks the survivor, restarts the service, and records the inventory invariant before/after. This only kills an API replica; payment execution is in Celery workers. It cannot be cited as a Celery worker crash or as proof of saga recovery after a worker SIGKILL.

## Allocation benchmark

```powershell
docker compose exec backend-1 python /harness/run.py allocation
```

The fixed seed runs 25 synthetic cases (1, 5, 10, 25, and 50 SKUs; five capacity distributions). It records shipment count, distance, explored states, elapsed time, fallback, and proof status in `allocation_benchmarks/benchmark_results.json`. Synthetic distances are not live shipping routes. A bounded result must not be described as proven optimal.

## Reports and statuses

Each command writes one UUID-named JSON and Markdown report under `harness/reports/`, with seed, configuration, repository SHA when available, scenario output, and untouched checks marked `NOT RUN`. Scenario statuses are:

- `PASS`: the scenario completed and its asserted evidence passed.
- `FAIL`: a measured invariant or assertion failed, or the harness encountered a request-level infrastructure error.
- `INCONCLUSIVE`: execution completed without a demonstrated pass, such as unresolved UNKNOWN payment state or a bounded search without proof.
- `NOT RUN`: the scenario was not executed.

The current checked-in tests include PostgreSQL-specific concurrency cases and live two-replica HTTP tests. They skip on SQLite or unless Compose replicas are available. Run them against PostgreSQL to obtain database locking evidence.
