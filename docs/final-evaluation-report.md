# Final Evaluation Report

**Project:** Aptos P1 - Omnichannel Inventory Reservation and Allocation  
**Audit date:** 2026-12-08  
**Repository HEAD at audit start:** `f37f1ebf360d5f7fa5466ac8845e6c2596f3f4cd` (`verification harness`)  
**Working tree:** Phase 6 documentation and harness audit fixes are uncommitted.  
**Original assessment statement/candidate guidelines:** not present in the repository or supplied with the Phase 6 attachment. This traceability table follows the detailed Phase 6 requirements and the checked-in architecture documents.

Statuses use only `PASS`, `FAIL`, `INCONCLUSIVE`, or `NOT IMPLEMENTED`. A configured test, skipped test, or source file alone is not a passing runtime result.

## Requirements traceability

| Requirement | Implementation location | Test/evidence | Status |
|---|---|---|---|
| Inventory quantity balance and nonnegative counters | `backend/apps/inventory/models.py`, `services.py`; `harness/invariant_checks/database.py` | Inventory service tests passed on SQLite; PostgreSQL-wide query report was not run | INCONCLUSIVE |
| Safety stock preservation | Inventory DB constraints and reservation service recheck | Safety-stock unit tests passed on SQLite; PostgreSQL row-lock run not executed | INCONCLUSIVE |
| Five-minute active reservation expiry | `backend/apps/inventory/services.py`, `apps/reservations/tasks.py`; Beat schedule in `config/celery.py` | Lifecycle tests passed; real-time 360-second observation not run | INCONCLUSIVE |
| Reservation lifecycle and cancellation | `apps/reservations/{models,services,views,tasks}.py` | API and lifecycle tests passed; 59-test suite | PASS |
| Idempotency on reservation create, cancel, and checkout writes | `apps/idempotency/services.py`, reservation and checkout API views | Replay/conflicting-body unit tests passed; 500-case live replay not run | INCONCLUSIVE |
| Concurrent requests across two API replicas | Shared PostgreSQL config and unique idempotency constraints; `tests/concurrency`, `tests/integration/test_replica_http.py` | Eight PostgreSQL concurrency tests and two live-replica tests skipped under SQLite/not-running Compose | INCONCLUSIVE |
| Persisted checkout saga and state transitions | `apps/checkout/{models,services,tasks}.py` | Saga success, decline, and recovery simulation tests passed | PASS |
| Payment success, decline, and UNKNOWN outcomes | `apps/payments/{models,providers}.py`; checkout services | Deterministic mock-provider tests passed | PASS |
| Payment reconciliation and no duplicate charge in tested crash windows | Checkout tasks/services and persisted provider ledger | Unknown reconciliation and lost-success-response tests passed; no real provider is used | PASS |
| Compensation and inventory rollback | `apps/checkout/services.py`, `apps/inventory/services.py` | Decline compensation and transaction rollback tests passed | PASS |
| Allocation shipment-count minimization | `apps/allocation/engine.py` | Unit test proves a strict improvement; 25 seeded benchmark cases, 7 with fewer shipments than greedy | PASS |
| Distance minimization after shipment count | Allocation engine | `test_optimizer_uses_distance_as_tiebreaker_for_equal_shipment_count` asserts the nearer one-node set wins | PASS |
| Allocation explanation API | `backend/apps/orders/allocation_views.py` | Implementation is present; live API/schema behavior not exercised in this audit | INCONCLUSIVE |
| Bounded optimizer proof reporting | Allocation result proof/termination fields | 25-case benchmark: two 50-SKU cases hit the 100 ms bound and reported optimality unproven | INCONCLUSIVE |
| API replica SIGKILL and surviving replica | `harness/fault_injection/crash_replica.py` | Docker Engine unavailable; no SIGKILL scenario executed | INCONCLUSIVE |
| Saga recovery after actual worker SIGKILL | Checkout recovery tasks and leases | Four deterministic crash-window tests passed; no actual Celery worker SIGKILL run | INCONCLUSIVE |
| Automated backend tests | `backend/apps/**/tests`, `backend/tests/**` | SQLite run: 59 passed, 10 skipped in 3.61 s | PASS |
| PostgreSQL integrity report | `harness/invariant_checks/database.py` | Query checker is implemented; no PostgreSQL database was available to query | INCONCLUSIVE |
| Docker Compose configuration | `docker-compose.yml`, Dockerfiles | `docker compose config --quiet` passed with `.env` copied from `.env.example` | PASS |
| Docker clean start, migrations, health, and live endpoints | Compose services | Not run: Docker Desktop Linux engine pipe was unavailable | INCONCLUSIVE |
| k6 load scenarios | `harness/` | Current request load driver is Python; no k6 scenario files are present | NOT IMPLEMENTED |
| Root README and design documentation | `README.md`, `docs/design-document.md`, `docs/*` | Updated against inspected source; start commands remain unverified on a clean Docker host | INCONCLUSIVE |

## Test execution summary

| Check | Actual result |
|---|---|
| Complete backend suite with `config.settings.testing_sqlite` | **59 passed, 10 skipped in 3.61 s** |
| Skipped PostgreSQL concurrency tests | 8; all require PostgreSQL row locks |
| Skipped two-replica HTTP tests | 2; require both live Compose APIs |
| Harness poller, workload guard, invariant-checker, and false-PASS classification tests | 4 passed as part of full suite |
| `manage.py check` | No issues (0 silenced) |
| `manage.py makemigrations --check --dry-run` | No changes detected |
| `manage.py spectacular --validate` | Passed; allocation-explanation endpoint now has a declared response schema |
| `manage.py check --deploy` | No schema warning after the fix; 3 deployment warnings remain for missing HSTS, missing SSL redirect, and the intentionally short audit-only placeholder key |
| `docker compose config --quiet` | Passed after creating local `.env` from the example |
| Clean Docker startup / migration against PostgreSQL | Not run; Docker Engine unavailable |

Run `python harness/run.py regression` from the repository root with the project Python environment active. The latest run used `config.settings.testing_sqlite` and wrote `harness/reports/f19e86bd-6473-470e-b95e-7ecd74e3803a.json` and `.md`.

The SQLite test result does not verify PostgreSQL locking or database behavior. PostgreSQL tests must be run before making a concurrency-safety claim.

## Stress and idempotency evidence

- 5,000 checkout attempts: **NOT RUN**.
- Actual concurrency and per-replica distribution: **NOT RUN**. The harness now records total attempts, configured worker count, and request counts by API URL.
- Invariant sampling during live traffic: **NOT RUN** against PostgreSQL.
- 500 randomized idempotency replays and cross-replica duplicate requests: **NOT RUN**.
- Duplicate provider payments, orders, and movement audit over a live run: **NOT RUN**.
- A harness audit fix makes checkout polling continue through `PAYMENT_UNKNOWN` and only stop at terminal states. A second fix prevents request-level errors from producing a false `PASS`.

## Inventory integrity

No PostgreSQL rows were available for the final integrity query. Therefore, actual counts of inventory rows, reservations, movements, sagas, orders, payments, provider transactions, and violations are **NOT RUN**, not zero. The read-only checker now tests quantity balance, nonnegative quantities, safety-stock bounds, allocation/counter reconciliation, duplicate reservation stock effects, completed-saga/order consistency, successful-payment/order consistency, and provider idempotency-key duplicates.

## Payment and saga recovery

Unit tests cover success, decline, unknown payment retention, reconciliation, provider idempotency, manual review, and simulated failures before/after provider processing and during inventory confirmation/compensation. Those tests passed in SQLite. PostgreSQL concurrency and worker-process crash behavior remain unverified. The Compose `crash` harness kills an API replica, while the provider call runs in Celery; this is API failover evidence and cannot prove recovery from a Celery worker SIGKILL.

## Allocation benchmark

The actual benchmark command ran with deterministic synthetic inputs (seed `20261208`):

- 25 cases: 1, 5, 10, 25, and 50 SKUs across five capacity distributions.
- Strict shipment-count improvements over greedy: **7 cases**.
- Largest observed reduction: **13 to 1 shipments** in the 50-SKU `store_heavy` case.
- Two 50-SKU cases reached the 100 ms limit (109 ms and 110 ms measured) and correctly reported optimality unproven.
- The harness run is `INCONCLUSIVE` because those bounded cases did not prove optimality. It does not claim all benchmark cases are optimal.
- Machine-readable output: `harness/allocation_benchmarks/benchmark_results.json`.
- Run report: `harness/reports/304284ff-453b-427f-81f8-6ce6d7d5cedc.json` and `.md`.
- The runner returned `INCONCLUSIVE`; regression suite runner returned `PASS` with the SQLite-only skips listed above.

Distances are synthetic straight-line inputs, not live carrier routes.

## Phase 5 runtime requirements

| Scenario | Result |
|---|---|
| 5,000 checkout workload across two APIs | NOT RUN |
| 500 idempotency replay suite | NOT RUN |
| Database invariants before/during/after workload | NOT RUN against PostgreSQL |
| Actual API replica SIGKILL, surviving API, restart | NOT RUN |
| Actual worker SIGKILL during payment/saga transition | NOT RUN |
| Real-time six-minute expiry observation | NOT RUN |
| Unknown-payment stock retention in live runtime | NOT RUN |
| PostgreSQL concurrency suite | NOT RUN; SQLite run skipped the eight lock tests |

Docker CLI and Compose are installed, but `docker version` could not connect to `//./pipe/dockerDesktopLinuxEngine`. This prevented all container startup and runtime scenarios.

## Docker and clean-start results

Compose YAML/interpolation validation passed. PostgreSQL/Redis health, migrations, both API replicas, Celery workers/Beat, frontend, API health response, seeded data, and recovery after restart were **NOT RUN** because the engine was offline. Copying `.env.example` to `.env` for syntax validation used placeholders only; the local `.env` must not be committed.

## Clean submission package

- Folder beside the repository: `Keerthivasan_E_P1/`.
- ZIP beside the repository: `Keerthivasan_E_P1.zip`.
- Required README, design PDF, architecture/database/consistency/failure/API docs, backend, frontend, harness, Compose file, `.env.example`, and dependency file are present.
- The archive was extracted to a temporary directory and `docker compose config --quiet` passed after copying `.env.example` to `.env` inside that temporary copy.
- The package excludes `.git`, `.env`, virtual environments, `node_modules`, Python caches, local databases, and generated logs.
- An actual container start from the extracted package remains unverified because the Docker engine was unavailable.

## Known limitations and remaining risks

- No original candidate brief was available for independent line-by-line audit.
- Production settings still need a real strong secret and an explicit HTTPS/HSTS policy (or documented TLS enforcement at the reverse proxy); the audit used a non-secret short placeholder.
- No live PostgreSQL integrity data, API concurrency, HTTP replica, stress, expiry, or SIGKILL evidence exists yet.
- k6 scripts are not implemented; the available load driver is Python.
- Actual saga recovery after worker SIGKILL remains unverified; existing tests simulate failure windows.
- Authentication and tenant authorization are not implemented. `X-Client-ID` is assessment-level scoping only.
- Payment is a mock, distances are not route distances, and manual review has no operator UI.
- Optimizer time/state limits intentionally allow an unproven best-so-far result.
- README commands were not tested on a clean Docker environment.

## Final submission checklist

- [x] Traceability and evaluation limits recorded without fabricated passing results.
- [x] Root README and design document updated from the code inspected.
- [x] Interview preparation document created.
- [x] Allocation benchmark and local regression tests executed.
- [x] Allocation explanation API added to validated OpenAPI schema.
- [x] Phase 6 harness findings fixed and covered by four tests.
- [ ] PostgreSQL concurrency and integrity suite executed.
- [ ] Compose clean-start and health checks executed from an empty database.
- [ ] 5,000-attempt load, 500-replay, six-minute expiry, and actual SIGKILL scenarios executed.
- [x] Design PDF generated and visually inspected (one page).
- [x] Clean submission ZIP built, extracted, checked for required/excluded files, and Compose configuration validated.

**Submission readiness:** not yet established. The local suite and allocation benchmark provide useful evidence, but the required PostgreSQL and live-container checks must still pass on a host with Docker Engine available.
