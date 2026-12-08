# Aptos P1 Design Document

## A. Problem and assumptions

The system accepts omnichannel requests for scarce SKU quantities and holds stock across warehouses and store backrooms before checkout. Stock is counted as integer units per fulfilment node and SKU. A reservation hold lasts five minutes after it becomes active. The assessment uses a mock payment provider and caller-supplied customer identity; production authentication, payment credentials, and shipping integrations are outside scope.

## B. Architecture

The application is a modular Django REST Framework monolith with two API replicas, one PostgreSQL database, Redis as a Celery broker, and separate default and recovery workers. A transactional PostgreSQL outbox publishes asynchronous work. The React/Vite client calls the API. The mock payment adapter and allocation engine are application modules rather than services.

```mermaid
flowchart LR
  C[Client] --> A1[Django API replica 1]
  C --> A2[Django API replica 2]
  A1 --> PG[(PostgreSQL source of truth)]
  A2 --> PG
  PG --> O[Transactional outbox]
  O --> R[(Redis broker)]
  R --> CW[Celery default worker]
  R --> RW[Celery recovery worker]
  CW --> PG
  RW --> PG
  CW --> P[Mock payment provider + persisted ledger]
  A1 --> E[Allocation engine]
  A2 --> E
  E --> PG
```

Reservation requests persist before background allocation. Checkout persists its saga before workers contact the payment adapter. Redis can lose messages without losing inventory or saga state; the outbox and periodic recovery scans rediscover durable work.

## C. Data model

`FulfilmentNode` and `SKU` are reference entities. `Inventory` has one row per node/SKU with initial, available, reserved, sold, and safety-stock quantities. A `Reservation` has requested `ReservationItem` rows and `ReservationItemAllocation` rows linking each item to its stock rows. `InventoryMovement` records reserve, release, sale, and adjustment operations with a unique operation key. `IdempotencyRecord` stores scoped request identity, canonical payload hash, and replayable response. `CheckoutSaga` has one `Payment` intent and may have one `CustomerOrder`; `CheckoutEvent`, reservation audit events, and `OutboxEvent` record transitions and asynchronous work.

## D. Consistency model

PostgreSQL is authoritative. Inventory service methods execute in database transactions and lock only the selected inventory rows in deterministic node/SKU order. After locking, they recheck available quantity, safety stock, and node/SKU activity. Each transition updates inventory counters, allocation/state rows, and movement records atomically. Database checks enforce nonnegative counters, `safety_stock_qty <= available_qty`, and `sold_qty + reserved_qty + available_qty = initial_qty`; unique constraints protect node/SKU rows, idempotency scopes, orders, payments, and movement operation keys.

Idempotency is stored in PostgreSQL and scoped by client, method, route, and key. A matching payload replays the stored response; a changed payload under the same key returns HTTP 409. The unique index coordinates concurrent requests across API replicas. Redis is transport only and never arbitrates stock.

## E. Failure handling

A payment decline starts compensation, releasing the held allocation once through the inventory service. A timeout or ambiguous result becomes `UNKNOWN`; the hold remains reserved while the worker queries the provider with the stable provider idempotency key. Exponential retry eventually reaches `MANUAL_REVIEW` without releasing stock. A worker crash leaves the saga/outbox state in PostgreSQL; leases and recovery scans resume work. Active cart holds expire after five minutes, while `CHECKOUT_PENDING` holds are excluded from cancellation and expiry. An API replica kill demonstrates API failover only; it does not kill the Celery payment worker.

## F. Allocation strategy

The baseline allocates each SKU independently to nearby eligible nodes. The optimizer searches node subsets with a bounded branch-and-bound procedure and a feasible greedy incumbent. Its objective is lexicographic: minimize selected fulfilment nodes, then minimize total Haversine distance. Capacity is `available_qty - safety_stock_qty`; SKU demand may split across selected nodes. State and time limits are configurable. The response stores explored states, termination reason, fallback, and whether shipment-count and overall optimality were proven. Missing coordinates disable the distance objective rather than inventing route data.

## G. Tradeoffs and limitations

The modular monolith keeps stock and reservation changes in local transactions without distributed locks. The cost is explicit saga/retry logic and a shared database. The payment provider is a local mock, client identity is unauthenticated, manual review is not operated through a dashboard, and distances are straight-line estimates. Allocation search is bounded and may not prove optimality. PostgreSQL concurrency, full load, expiry timing, and crash scenarios must be run in Docker before those runtime properties are considered verified; the evidence state is summarized in `final-evaluation-report.md`.
