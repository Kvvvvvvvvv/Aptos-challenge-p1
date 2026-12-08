# Consistency and concurrency model

## Phase 1–2 implementation

PostgreSQL is authoritative for the implemented inventory, reservation, idempotency, audit, and outbox records. Order, payment, and checkout saga behavior is not implemented in Phase 2. Redis contains Celery broker messages and may be lost or replay messages without changing business state. Both Django replicas use the same PostgreSQL database; no replica-local memory, cache entry, or Redis key grants stock.

The implemented transition paths are:

- no two successful reservations can consume the same available units;
- counters never become negative and obey the stock equation;
- a reservation hold expires exactly five minutes after successful activation, according to the database clock;
- every write transition has a durable idempotency key or action identity;
- duplicate task delivery and process restarts are handled through persisted state, stable movement keys, and recovery scans.

The implementation uses database transactions, row locks, constraints, idempotency records, stable movement IDs, and persistent audit records. SQLite tests cover non-locking behavior only. PostgreSQL concurrency and live two-replica verification are still required before claiming cross-replica concurrency safety; configuration alone does not prove row-lock behavior.

## Stock invariant and transitions

For each fulfilment node and SKU, maintain:

```text
sold_qty + reserved_qty + available_qty = initial_qty
```

All fields are integer quantities and must be nonnegative. `available_qty` includes both currently sellable units and the protected safety-stock floor. A request for quantity `q` may reserve only when `available_qty - safety_stock_qty >= q`.

| Operation | `sold_qty` | `reserved_qty` | `available_qty` | Equation preserved |
|---|---:|---:|---:|---|
| New reservation of `q` | 0 | +q | -q | Yes |
| Release/cancel/expiry of `q` | 0 | -q | +q | Yes |
| Confirm sale of held `q` | +q | -q | 0 | Yes |
| Receipt of `q` | 0 | 0 | +q and `initial_qty` +q | Yes |
| Return of sold `q` | -q | 0 | +q and `initial_qty` unchanged | Yes |
| Shrink/stock adjustment of `q` | depends on source bucket | 0 or +/- | corresponding opposite adjustment | Yes |

Adjustment rules must reject a decrement that would make a bucket negative. Any authorized adjustment updates the stock row and inserts an inventory movement in the same transaction. A reservation's rows are released only once by a conditional state transition; repeated release attempts see the terminal state and do nothing.

Safety stock is a threshold, not a fourth stock bucket, so it is not double-counted in the invariant. A change to safety stock does not change physical quantity, but it must satisfy `0 <= safety_stock_qty <= available_qty` and affects future reservation eligibility.

## Isolation and locking

Use PostgreSQL `READ COMMITTED` with explicit row-level locks for stock-changing flows. This is sufficient when every counter transition follows the locking protocol and constraints; serializable isolation would add retries without replacing correct row ownership. Re-evaluate conditions after a lock is acquired. Do not lock the inventory table globally.

For each transaction, acquire overlapping rows in this canonical order:

1. idempotency record(s), sorted by `(client_scope, key)`;
2. saga row(s), then order row(s), then reservation row(s), each sorted by primary key;
3. payment row(s), sorted by primary key;
4. inventory row(s), sorted lexicographically by `(fulfilment_node_id, sku)` (or numeric node id then SKU);
5. insert movement and outbox rows, which are new append-only rows.

The operation should avoid holding unrelated rows longer than needed. If an implementation needs to lock a different set of domain entities in a transaction, revise and document the total order before adding that path. Never acquire a reservation lock after an inventory lock in one code path while another path acquires them in the reverse order.

### Reservation operation

1. Validate request syntax and claim the idempotency key in one short transaction. Create a `PENDING` reservation resource, its requested SKU/quantity lines, the stable `202` response body, and an outbox work event. Commit before the worker starts. A matching retry always receives the same saved `202` response, even after the operation's state changes; GET exposes the current state.
2. In a new worker transaction, lock the pending reservation, select all candidate `(node, SKU)` inventory rows in canonical order with `SELECT ... FOR UPDATE`, and calculate a feasible all-or-nothing node assignment. Missing SKUs or unavailable stock set the reservation to `REJECTED` and commit no stock changes.
3. Validate each requested quantity against `available_qty - safety_stock_qty` after lock acquisition. If any item cannot be fully held, reject the whole request.
4. For a feasible request, update every row's reserved/available counters and version; add movement rows and allocation rows; set `held_at` and `expires_at = held_at + interval '5 minutes'`; change the reservation to `ACTIVE`; record a lifecycle audit event.
5. Commit all stock changes and reservation state together. If any item fails, rollback all row changes so the multi-line reservation is all-or-nothing.

Where a stock row may be absent, create/setup it through a unique `(node, sku)` insert, then retry the locked read after handling the uniqueness conflict. Do not interpret a missing row as zero and then perform an unlocked insert.

### Competing requests

When two replicas reserve the same node/SKU, PostgreSQL grants the row lock to one transaction. The first transaction tests the current sellable balance and updates the counters. The second waits, then reads the committed balance and either reserves what remains above safety stock or rejects. A conditional `UPDATE ... WHERE available_qty - safety_stock_qty >= q` plus affected-row check is a useful final guard. `CHECK` constraints on all counters and the balance invariant catch invalid writes even if an application path is defective.

Multi-SKU reservations lock all inventory rows in the same sorted order, preventing the common deadlock pattern where one request locks SKU A then B while another locks B then A. PostgreSQL deadlock/serialization errors still require bounded transaction retry with the same idempotency record.

## Reservation expiry and checkout boundary

`expires_at` is set at activation and is not extended on duplicate API calls. It defines the exact five-minute lifetime of the cart's `ACTIVE` hold. The Phase 2 `mark_checkout_pending` service locks the reservation and changes `ACTIVE` only if `expires_at > database_now`; this changes ownership to a checkout boundary without implementing checkout. Expiry changes only `ACTIVE` to `EXPIRED` if `expires_at <= database_now`. These transitions serialize via the reservation row lock. `CHECKOUT_PENDING` is excluded from the expiry scan and remains reserved for future checkout work.

```mermaid
stateDiagram-v2
    [*] --> PENDING: request accepted
    PENDING --> ACTIVE: stock held; set held_at and expires_at
    PENDING --> REJECTED: invalid/unavailable stock
    ACTIVE --> EXPIRED: expires_at reached; release stock
    ACTIVE --> CANCELLED: customer cancellation; release stock
    ACTIVE --> CHECKOUT_PENDING: checkout accepted before expires_at
    CHECKOUT_PENDING --> CONFIRMED: payment and order complete
    CHECKOUT_PENDING --> COMPENSATED: decline/no-charge or confirmed reversal
    REJECTED --> [*]
    EXPIRED --> [*]
    CANCELLED --> [*]
    CONFIRMED --> [*]
    COMPENSATED --> [*]
```

The `CHECKOUT_PENDING → CONFIRMED/COMPENSATED` paths shown above describe the future checkout boundary only; Phase 2 implements the transition into `CHECKOUT_PENDING`, but not its exits.

Cancellation and expiry both require the reservation row lock and an `ACTIVE` state predicate, then release all mapped inventory in one transaction. For `CHECKOUT_PENDING`, cancellation is a saga compensation request; it cannot release stock while payment is unknown or known successful without resolving/reversing the payment first.

Celery Beat scans due reservations every five seconds. The expiry task claims rows with `FOR UPDATE SKIP LOCKED`; the release service locks each reservation, checks current state and database expiry, then releases stock and records movements/audit in the same transaction. Stable movement keys make retries harmless. A separate 15-second recovery scan requeues stale `PENDING` reservations through PostgreSQL outbox rows using the idempotency processing lease.

## Idempotency across replicas

The current idempotency unique constraint is on `(client_id, method, request_path, idempotency_key)` and is shared across replicas. Records store a canonical request hash, state, operation/resource reference, processing lease, and original response status/body. Reservation creation saves a stable `202` acceptance response before background work begins. Cancellation saves its final synchronous response in the same transaction as stock release. Repeated requests return the saved response. GET reports current reservation progress; completing background work does not rewrite the original create response.

The first request inserts `PROCESSING` and commits the operation and saved response before longer work starts. A concurrent insert of the same scoped key waits on the unique constraint, then reads the winner's row. A changed canonical request returns `409 Conflict`. A stale pending-reservation lease is reclaimed by the recovery queue only after locking and rechecking the current reservation and idempotency state. Validation errors before acceptance leave no idempotency row.

Idempotency does not make external side effects transactional. Payment uses its own stable provider key and reconciliation. Inventory uses unique movement/action IDs. Saga transitions use conditional state updates. Those domain-level identities protect the gap between a committed database change and a lost HTTP response.

## Saga and external calls

Persist the intent/state and stable provider key, commit, call the provider without a database transaction, then persist the observed result in another short transaction. A crash between provider acceptance and result persistence may cause a retry; retry with the same provider key or query the provider before issuing another charge. `UNKNOWN` and `RECONCILIATION_REQUIRED` keep the reservation held. A confirmed no-charge result can enter compensation; a confirmed charge proceeds toward allocation/order confirmation.

Allocation runs against a snapshot for search. For each SKU, candidate capacity at a node is its sellable unreserved amount plus the current reservation's own held quantity at that node; stock held for other reservations is unavailable. The winning assignment may retain or transfer this reservation's held units. In a short commit transaction, lock the reservation and every source/destination inventory row in canonical order, revalidate, then update all reserved/available counters and movement rows atomically. If any selected node no longer has the required capacity, do not partially mutate: release locks, recompute with fresh stock a bounded number of times, and then follow the configured failure/compensation path. A transfer never makes inventory available to a competing reservation in between its release and destination hold because both are in the same transaction.

## Two replicas and background delivery

Both replicas serialize through PostgreSQL locks and unique constraints, not affinity or local locks. A request may move between replicas at any point and observe the same committed operation state. Celery is at-least-once: acknowledge/retry behavior can redeliver; workers must use stable task IDs, locks/leases, and conditional transitions. Use `FOR UPDATE SKIP LOCKED` for work claiming so independent workers take different rows. A lease is reclaimable after its expiry, including after `kill -9`.

Outbox rows are written in the same database transaction as the state they announce. Publishing may happen more than once; marking `published_at` after broker publication has a crash window in both directions, so consumers remain idempotent. Expiry and stale-pending scans use PostgreSQL state to recover missed work if Redis loses a task. The outbox and Redis are delivery aids, not sources of truth.

## What this does not guarantee

- No finite transaction protocol gives exactly-once execution across PostgreSQL, Redis, and an external payment provider. The design gives durable transitions and idempotent/reconcilable effects.
- A bounded allocation search may stop before finding the global optimum; report search status and objective of the returned allocation.
- Database failover durability depends on PostgreSQL deployment and backup configuration, which are outside the current local Compose setup.
