# Interview Preparation

These answers describe the checked-in implementation. Runtime claims that still need PostgreSQL/Docker evidence are called out in the evaluation report.

## 1. Why is PostgreSQL the source of truth?

Inventory counters, reservation allocations, saga transitions, idempotency responses, payment intents, orders, and outbox rows are durable relational state. Transactions and constraints make those values authoritative across API and worker processes. Redis only transports Celery messages; losing Redis does not erase the stock ledger.

## 2. How does the design prevent overselling across two replicas?

Both replicas point to the same PostgreSQL database. The inventory service starts a transaction, locks selected inventory rows, rechecks sellable stock after safety stock, and updates the counters and movements together. Database checks reject negative or unbalanced stock. PostgreSQL concurrency tests exist but were skipped in the current SQLite-only run, so production-like locking still needs live verification.

## 3. Why row locks instead of one global inventory lock?

Only the stock rows needed by the request are locked, so unrelated SKU/node requests can proceed independently. For multi-row operations, the service orders locks by fulfilment node and SKU to reduce deadlock risk. A single global lock would serialize the whole inventory workload.

## 4. How does idempotency work across replicas?

The API stores the client scope, method, route, key, canonical request hash, and original response in PostgreSQL. A unique constraint arbitrates simultaneous inserts from both replicas. Same key and same body replays the saved response; same key with a different body returns 409. It survives process restarts because it is database state.

## 5. How does five-minute expiry work?

When inventory is successfully reserved, the service persists `held_at` and `expires_at = held_at + 5 minutes`. Celery Beat schedules an expiry scan, while outbox events and periodic scans rediscover due work. Expiry releases stock through the transactional inventory service; late workers recheck reservation status and time.

## 6. Why can’t CHECKOUT_PENDING reservations expire?

Checkout atomically transfers a valid active reservation to `CHECKOUT_PENDING`. Expiry and cancellation target only `ACTIVE` reservations, so the checkout saga owns the hold while payment is pending or unknown. This avoids releasing inventory while an external charge might have succeeded.

## 7. How is payment UNKNOWN reconciled?

The saga keeps the inventory reserved and records the unknown result. A worker looks up the payment using the provider reference and stable provider idempotency key, then retries with backoff. If repeated reconciliation cannot establish the outcome, the saga enters `MANUAL_REVIEW` without releasing stock.

## 8. How does saga recovery work after a process crash?

Each saga step and outbox event is persisted transactionally. Workers claim a saga under a row lock with a lease. If a worker disappears, the lease expires and recovery scanning can enqueue the same persisted saga state again. Existing tests simulate failure points, but a real Celery worker SIGKILL has not been tested yet.

## 9. How does compensation avoid releasing stock twice?

Compensation is a state-checked database transaction. It locks the reservation and inventory rows, writes movement records with stable operation keys, and changes the reservation to a terminal compensated state. A repeated request sees the completed transition, while the database unique key prevents reusing a movement operation. Concurrent behavior still requires PostgreSQL test evidence.

## 10. How does allocation minimize shipment count before distance?

The branch-and-bound search tests feasible node subsets. It compares shipment count first and total customer-to-node Haversine distance second. The optimizer starts with a feasible greedy assignment, so it retains a known feasible result if the search budget expires.

## 11. Why can greedy allocation fail to minimize shipments?

The baseline chooses nodes independently for each SKU. A near node that holds one SKU and a different near node that holds another can create two shipments, even when one farther node has enough of both SKUs. The optimizer considers the joint node set.

## 12. What happens when search limits are reached?

The optimizer stops at its configured state or time limit, returns its best feasible assignment so far, and records the termination reason and proof flags. It must not claim the shipment count or distance is optimal unless the corresponding search completed. The current synthetic benchmark had two 50-SKU cases that reported a time limit and unproven optimality.

## 13. What if payment succeeds but inventory confirmation fails?

The payment success and saga step are persisted before inventory confirmation. Confirmation runs transactionally; if it fails, its stock/order changes roll back, and the saga remains recoverable at the confirmation step. Reprocessing uses the same provider idempotency key rather than charging again. Persistent confirmation failure can require manual review; real provider behavior is outside this mock integration.

## 14. What are the largest tradeoffs and limitations?

The modular monolith and shared PostgreSQL transactions simplify inventory correctness, but create a shared database dependency. The optimizer is bounded and sometimes cannot prove optimality in time. The payment provider is a mock, customer identity is not authenticated, manual review has no operator UI, and distance is straight-line rather than a shipping quote. Live PostgreSQL concurrency, load, expiry, and SIGKILL evidence remains outstanding.
