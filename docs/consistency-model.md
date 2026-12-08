# Consistency and concurrency model

## Guarantees

PostgreSQL is the only authority for inventory, reservations, orders, payments, idempotency, and saga state. Redis contains broker messages and may be lost or replay messages without changing the business truth. Both Django replicas use the same PostgreSQL primary; no replica-local memory, cache entry, or Redis key grants stock.

The target guarantees are:

- no two successful reservations can consume the same available units;
- counters never become negative and obey the stock equation;
- a reservation expires exactly five minutes after its persisted creation time, according to the database clock;
- every write transition has a durable idempotency key or action identity;
- external payment uncertainty is represented as state and never inferred to mean failure;
- duplicate task delivery and process restarts do not repeat a committed stock movement or order transition.

These are design guarantees to implement and verify. The current scaffold does not yet provide them.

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
4. For a feasible request, update every row's reserved/available counters and version; add movement rows and allocation rows; set `held_at` and `expires_at = held_at + interval '5 minutes'`; change the reservation to `ACTIVE`; add an outbox expiry event.
5. Commit all stock changes and reservation state together. If any item fails, rollback all row changes so the multi-line reservation is all-or-nothing.

Where a stock row may be absent, create/setup it through a unique `(node, sku)` insert, then retry the locked read after handling the uniqueness conflict. Do not interpret a missing row as zero and then perform an unlocked insert.

### Competing requests

When two replicas reserve the same node/SKU, PostgreSQL grants the row lock to one transaction. The first transaction tests the current sellable balance and updates the counters. The second waits, then reads the committed balance and either reserves what remains above safety stock or rejects. A conditional `UPDATE ... WHERE available_qty - safety_stock_qty >= q` plus affected-row check is a useful final guard. `CHECK` constraints on all counters and the balance invariant catch invalid writes even if an application path is defective.

Multi-SKU reservations lock all inventory rows in the same sorted order, preventing the common deadlock pattern where one request locks SKU A then B while another locks B then A. PostgreSQL deadlock/serialization errors still require bounded transaction retry with the same idempotency record.

## Reservation expiry and checkout boundary

`expires_at` is fixed at creation and is not extended on duplicate API calls. It defines the exact five-minute lifetime of the cart's `ACTIVE` hold. Checkout reads the database clock and conditionally changes `ACTIVE` to `CHECKOUT_PENDING` only if `expires_at > database_now`, in the same transaction that creates the saga. This changes ownership from the expiring cart hold to the persisted checkout saga; it does not move the timestamp or make an expired cart valid. Expiry changes only `ACTIVE` to `EXPIRED` if `expires_at <= database_now`. These predicates serialize via the reservation row lock: one transition wins and the other observes a non-active state. `CHECKOUT_PENDING` remains reserved while payment is unknown and ends only through saga confirmation or compensation. A delayed Celery task cannot authorize an expired checkout or release a saga-owned hold.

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

Cancellation and expiry both require the reservation row lock and an `ACTIVE` state predicate, then release all mapped inventory in one transaction. For `CHECKOUT_PENDING`, cancellation is a saga compensation request; it cannot release stock while payment is unknown or known successful without resolving/reversing the payment first.

Expiry tasks use `(reservation_id, expiry_version)` or the reservation ID plus fixed expiry timestamp as their stable identity. Repeating the task checks current status and timestamp before returning inventory. A periodic database scan covers lost/delayed broker messages; an outbox row committed with the reservation allows task publication to be retried.

## Idempotency across replicas

The `idempotency_record` unique constraint on `(client_scope, key)` is shared across replicas. Store method, normalized route, canonical request hash, state, operation/resource reference, expiry, and the original response status/body. Both write endpoints create a durable operation resource and stable `202` acceptance response before background work begins. Repeated requests, including those arriving while processing, return that exact saved status/body. GET on the resource reports current progress. Completing background work changes the idempotency processing state but does not rewrite the original response.

The first request inserts `PROCESSING` and commits the operation and saved `202` response before longer work starts. A concurrent insert of the same key waits on the unique constraint, then reads the winner's row. Same key with a different request identity or hash returns `409 Conflict`. Same key with the same hash returns the same initial response even while work is running. Resource GET endpoints expose the latest representation. A stale lease can be reclaimed after a crash only by first checking whether the operation already committed.

Idempotency does not make external side effects transactional. Payment uses its own stable provider key and reconciliation. Inventory uses unique movement/action IDs. Saga transitions use conditional state updates. Those domain-level identities protect the gap between a committed database change and a lost HTTP response.

## Saga and external calls

Persist the intent/state and stable provider key, commit, call the provider without a database transaction, then persist the observed result in another short transaction. A crash between provider acceptance and result persistence may cause a retry; retry with the same provider key or query the provider before issuing another charge. `UNKNOWN` and `RECONCILIATION_REQUIRED` keep the reservation held. A confirmed no-charge result can enter compensation; a confirmed charge proceeds toward allocation/order confirmation.

Allocation runs against a snapshot for search. For each SKU, candidate capacity at a node is its sellable unreserved amount plus the current reservation's own held quantity at that node; stock held for other reservations is unavailable. The winning assignment may retain or transfer this reservation's held units. In a short commit transaction, lock the reservation and every source/destination inventory row in canonical order, revalidate, then update all reserved/available counters and movement rows atomically. If any selected node no longer has the required capacity, do not partially mutate: release locks, recompute with fresh stock a bounded number of times, and then follow the configured failure/compensation path. A transfer never makes inventory available to a competing reservation in between its release and destination hold because both are in the same transaction.

## Two replicas and background delivery

Both replicas serialize through PostgreSQL locks and unique constraints, not affinity or local locks. A request may move between replicas at any point and observe the same committed operation state. Celery is at-least-once: acknowledge/retry behavior can redeliver; workers must use stable task IDs, locks/leases, and conditional transitions. Use `FOR UPDATE SKIP LOCKED` for work claiming so independent workers take different rows. A lease is reclaimable after its expiry, including after `kill -9`.

Outbox rows are written in the same database transaction as the state they announce. Publishing may happen more than once; marking `published_at` after broker publication has a crash window in both directions, so consumers must remain idempotent. The PostgreSQL state and periodic scans provide recovery if Redis loses a task. The outbox is a delivery aid, not a second source of truth.

## What this does not guarantee

- No finite transaction protocol gives exactly-once execution across PostgreSQL, Redis, and an external payment provider. The design gives durable transitions and idempotent/reconcilable effects.
- A bounded allocation search may stop before finding the global optimum; report search status and objective of the returned allocation.
- Database failover durability depends on PostgreSQL deployment and backup configuration, which are outside the current local Compose setup.
