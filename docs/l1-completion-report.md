# Level 1 Implementation and Verification Report

> **Verification status: PARTIAL**  
> The full local suite passes, but PostgreSQL concurrency and live two-replica tests could not run because Docker Engine is unavailable. Zero-overselling across concurrent PostgreSQL requests is therefore not verified by this run.

## Scope and result

The existing repository already contained the L1 reservation, expiry, checkout, decline-compensation, and persistent idempotency paths. I retained those services and endpoints, added targeted checkout idempotency assertions, and ran the complete backend suite. This report distinguishes tested behavior from PostgreSQL-only behavior that remains unverified.

The branch for this work is `feature/l1-reservation-checkout`, based on the latest fetched `origin/main` (`df0666b`).

## L1 requirements and responsible code

| Requirement | Existing implementation | Evidence from executed tests |
|---|---|---|
| Reservation request validation and durable request capture | `backend/apps/reservations/views.py`; `backend/apps/reservations/serializers.py`; `backend/apps/idempotency/services.py` | Reservation API tests cover successful creation, replay, conflicting payload (HTTP 409), and missing key. |
| Atomic stock allocation, safety stock, and all-or-nothing reservation | `backend/apps/inventory/services.py`; inventory constraints in `backend/apps/inventory/models.py` | Inventory service tests cover successful hold, insufficient stock, protected safety stock, rollback across SKUs, release, sale, and invariant checks. |
| Five-minute hold and due-reservation expiry | `backend/apps/inventory/services.py`; `backend/apps/reservations/tasks.py`; Celery Beat in `backend/config/celery.py` | Tests assert `expires_at - held_at == 5 minutes`, controlled-time expiration, duplicate expiry delivery, and checkout-protected holds. |
| Checkout protection and mock payment flow | `backend/apps/checkout/views.py`; `backend/apps/checkout/services.py`; `backend/apps/checkout/tasks.py`; `backend/apps/payments/providers.py` | Checkout tests exercise successful payment and explicit decline. |
| Successful sale confirmation and one order | `backend/apps/inventory/services.py`; `backend/apps/checkout/services.py`; `backend/apps/orders/models.py` | Checkout test checks confirmed reservation, sale movement, order, single payment, retry behavior, and stock invariant. |
| Decline compensation exactly once | `backend/apps/checkout/services.py`; `backend/apps/inventory/services.py` | Decline test checks compensated state, restored stock, one release movement, and no order. |
| Persistent idempotency | `backend/apps/idempotency/models.py`; `backend/apps/idempotency/services.py`; reservation and checkout views | SQLite API tests verify replay and key/payload conflict; PostgreSQL unique-index races remain unverified in this run. |
| Shared inventory database authority | `backend/config/settings/base.py`; `docker-compose.yml` | Configuration points both API replicas at the same PostgreSQL service. Runtime use of both replicas was not possible in this run. |

### Locking and database protections

Inventory-changing service paths use `transaction.atomic()` and `select_for_update()` on inventory rows sorted by fulfilment node, SKU, and primary key. Reservation stock is rechecked after locks are acquired. PostgreSQL constraints include nonnegative inventory counters, `safety_stock_qty <= available_qty`, and the stock-balance equation. Inventory movement operation keys are unique.

These are code and schema observations, not proof of runtime concurrency correctness. SQLite does not provide the PostgreSQL row-lock behavior required for the concurrency claim.

## API endpoints

| Method | Path | Purpose | Idempotency key |
|---|---|---|---|
| `GET` | `/health/` | Database and broker health check | Not a write |
| `GET` | `/api/inventory/` | List/filter inventory | Not a write |
| `GET` | `/api/inventory/{id}/` | Read inventory row | Not a write |
| `POST` | `/api/reservations/` | Create reservation request | Required |
| `GET` | `/api/reservations/{id}/` | Read reservation state | Not a write |
| `POST` | `/api/reservations/{id}/cancel/` | Cancel and release an active hold | Required |
| `POST` | `/api/checkout/` | Start checkout for an active reservation | Required |
| `GET` | `/api/checkout/{id}/` | Read checkout, payment, and order state | Not a write |

The reservation and checkout write views return the stored response for a repeated matching key and return HTTP 409 when a key is reused with a different canonical request. Idempotency rows and unique constraints are in PostgreSQL in the configured deployment. The API replica integration checks are present but were skipped because replicas were not running.

## Tests and checks executed

Commands run from `backend/`:

```powershell
$env:DJANGO_SETTINGS_MODULE = "config.settings.testing_sqlite"
..\.venv\Scripts\python.exe -m pytest -q
..\.venv\Scripts\python.exe manage.py check
..\.venv\Scripts\python.exe manage.py makemigrations --check --dry-run
```

Results:

- **60 passed, 10 skipped** in 6.61 seconds.
- The focused checkout test module passed: **16 passed**.
- `manage.py check`: **no issues**.
- `makemigrations --check --dry-run`: **no changes detected**.
- Eight row-lock concurrency tests were skipped because the active database was SQLite.
- Two API integration tests were skipped because both Compose replicas were not running.
- Docker CLI and Compose are installed, but `docker version` failed to connect to `//./pipe/dockerDesktopLinuxEngine`; PostgreSQL, Redis, and containers could not be started.

## Inventory invariant results

The tests assert for exercised inventory fixtures:

```text
sold_qty + reserved_qty + available_qty = initial_qty
```

They also check nonnegative counters and `available_qty >= safety_stock_qty`. The tested operations include reservation, adjustment, release, sale confirmation, checkout success, and decline compensation. No live PostgreSQL inventory rows were available for a whole-database invariant query. The invariant is verified by the SQLite test cases for their operations, but **not** against a running PostgreSQL deployment.

## Concurrency results

**Not verified in this run.** PostgreSQL race tests exist for the final available unit, multi-SKU locking, duplicate reservation creation/cancellation, two expiry workers, and concurrent checkout. All eight PostgreSQL concurrency tests were skipped under SQLite. The two tests that exercise requests across both HTTP replicas were also skipped because the Compose stack was unavailable.

The current result therefore does not establish zero overselling under simultaneous PostgreSQL requests or duplicate idempotency requests served by both replicas.

## Known limitations and later-level work

- Start Docker Desktop or provide a reachable PostgreSQL instance, then run the PostgreSQL concurrency and integration tests before claiming cross-replica zero-overselling.
- The two-replica idempotency test requires a seeded running Compose stack and has not run here.
- Payment is a mock. Real payment-provider integration is not part of L1 verification.
- This L1 report makes no claim about payment `UNKNOWN` reconciliation, worker crash recovery, production authentication/authorization, or production deployment hardening.
- k6 scenarios are not present; load testing is outside this L1 verification run.
- No frontend functionality is part of the L1 work.

## Current conclusion

The SQLite L1 regression suite and Django consistency checks pass. PostgreSQL migration application, row-lock concurrency, live API replica idempotency, and full Compose health checks remain unverified because Docker Engine is unavailable. L1 implementation work is present in the existing branch history, with targeted checkout idempotency assertions added on `feature/l1-reservation-checkout`; treat PostgreSQL concurrency sign-off as outstanding until those checks run successfully.
