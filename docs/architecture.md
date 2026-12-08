# System architecture

## Goals and scope

This design targets the assessment workload: five warehouses, 200 store backrooms, and 50 scarce SKUs. It is a modular monolith: one Django REST Framework application, deployed as two replicas, backed by one PostgreSQL database. Celery workers perform expiry and checkout recovery. Redis carries Celery messages only. The current payment adapter is a mock with its own persisted provider-result ledger; the adapter is called outside checkout transactions.

The design keeps business operations in domain modules and persisted state in PostgreSQL. It does not claim exactly-once delivery from Celery or exactly-once effects at a payment provider. It uses durable state, idempotent operations, and reconciliation to make retries safe.

## Component diagram

```mermaid
flowchart LR
    Client[Web client / assessment harness]
    FE[React + Vite]
    LB[Local reverse proxy or test client]
    API1[Django REST replica 1]
    API2[Django REST replica 2]
    DB[(PostgreSQL\nsource of truth)]
    Redis[(Redis\nCelery broker only)]
    W[Celery default worker]
    RW[Celery recovery / expiry worker]
    Beat[Celery Beat\nperiodic dispatch]
    Pay[Mock payment adapter and ledger]
    Outbox[Transactional outbox rows]

    Client --> FE
    FE --> LB
    LB --> API1
    LB --> API2
    API1 <--> DB
    API2 <--> DB
    API1 --> Outbox
    API2 --> Outbox
    Outbox --> Beat
    Beat --> Redis
    Redis --> W
    Redis --> RW
    W <--> DB
    RW <--> DB
    API1 -->|payment request / reconcile| Pay
    API2 -->|payment request / reconcile| Pay
    W -->|payment request / reconcile| Pay
```

`Outbox` in the diagram is a PostgreSQL table family, not a separate service. A small publisher process (normally part of the scheduled worker deployment) scans it and publishes task identifiers. If a publisher or worker is unavailable, persisted expiry timestamps and saga state remain queryable in PostgreSQL and are rediscovered after restart.

## Request and job flows

### Reservation request

1. The client submits a reservation request with an `Idempotency-Key`.
2. In a short transaction, the API claims or loads the shared PostgreSQL idempotency record, creates a `PENDING` reservation resource and consolidated requested SKU lines with stable identifiers, saves the initial `202` response, and inserts an outbox event. Same-key requests get that same response/body even while processing; a different request hash returns `409`.
3. A worker locks the pending reservation and required inventory rows in the global order described in [consistency-model.md](consistency-model.md), checks sellable quantity after safety stock, moves quantities from available to reserved, and writes line/movement records.
4. The hold transaction sets `held_at` and `expires_at = held_at + 5 minutes`, changes the reservation to `ACTIVE`, and adds an expiry outbox event. A worker may publish a delayed expiry task, while periodic expiry scanning provides a second discovery path. If stock is unavailable, the reservation becomes `REJECTED` with no partial hold; clients observe the final resource state through GET.
5. Checkout independently checks the persisted expiry against the database clock. A late expiry worker can never make an expired hold valid.

### Checkout and payment

1. `POST /api/checkout/` validates an active, unexpired, customer-owned reservation and atomically changes it to `CHECKOUT_PENDING` while creating a payment intent and persisted checkout saga. The order is created only after a confirmed successful payment. The original `expires_at` remains the cart hold deadline; expiry scanning only releases `ACTIVE` cart holds. A checkout started before expiry can keep stock held while payment is `UNKNOWN`. The API returns `202 Accepted` with a stable checkout identifier.
2. A durable outbox event causes a Celery worker to claim the next saga step using a lease and row lock. The worker persists its intent before calling the mock provider.
3. The provider call uses a stable provider idempotency key derived from the payment record. No PostgreSQL transaction is held during the network call.
4. A definitive decline moves the saga to compensation. A success is persisted and proceeds to confirmation of the existing reservation allocations and order creation. A timeout is `UNKNOWN`; the payment state and saga are retained, the reservation remains held, and reconciliation queries the provider before proceeding.
5. Reservation creation runs allocation search before taking stock row locks. Commit locks only chosen rows, rechecks current active flags and sellable quantity, and retries a bounded number of times if the snapshot became stale. Checkout confirms those persisted allocations without recomputing them.
6. Each transition and its outbox event commit together. A restarted worker resumes from persisted saga state, not process memory.

### Expiry and recovery jobs

Celery Beat schedules bounded scans for due reservations, unpublished outbox events, and recoverable sagas. A worker can also scan on startup. Each scan claims a small batch with `FOR UPDATE SKIP LOCKED`, commits claims quickly, and enqueues or executes idempotent work. Multiple replicas/workers may observe the same candidate; conditional state transitions and database constraints make only one transition effective. Redis ETA messages improve timeliness but are not the durable expiry schedule.

## Module responsibilities

| Module | Responsibility |
|---|---|
| `inventory` | Fulfilment nodes, SKU stock counters, safety stock, and append-only stock movement records. Owns the stock invariant. |
| `reservations` | Holds, line items, expiry timestamps, confirmation/cancellation states, and expiry transitions. |
| `orders` | Customer order identity and immutable order lines after confirmation. |
| `checkout` | Saga creation, persisted step transitions, leases, retries, and compensation orchestration. |
| `payments` | Provider adapter boundary, payment state, stable provider request key, and reconciliation results. |
| `allocation` | Pure greedy baseline and bounded branch-and-bound node-set optimization, persisted proof/termination metadata, and customer-facing explanation. The reservation inventory service applies the validated plan transactionally. |
| `idempotency` | Shared request identity/hash, in-progress operation reference, and replayable status/body. |
| `audit` | Append-only business transition events for operational traceability; not a source for live stock counters. |
| `common` | Small cross-domain exceptions, constants, permissions, and utilities only. |
| `config` | Django settings, URLs, WSGI, and Celery app configuration. |
| `harness` | Synthetic load inputs, k6 scenarios, concurrency races, fault injection, invariants, and allocation comparisons. |

## Deployment architecture

```mermaid
flowchart TB
    Browser[React/Vite frontend :5173]
    subgraph AppNetwork[Docker Compose network]
      B1[Django replica 1 :8000]
      B2[Django replica 2 :8000]
      CW[Celery default worker]
      CR[Celery recovery / expiry worker]
      CB[Celery Beat and outbox publisher\nsingle active scheduler]
      PG[(PostgreSQL)]
      R[(Redis)]
    end
    MP[Mock payment adapter and ledger]
    Browser --> B1
    Browser --> B2
    B1 --> PG
    B2 --> PG
    CW --> PG
    CR --> PG
    CB --> PG
    B1 --> R
    B2 --> R
    CW <--> R
    CR <--> R
    CB --> R
    B1 --> MP
    B2 --> MP
    CW --> MP
```

Both Django replicas use the same `POSTGRES_HOST`, database, user, and password and the same Redis broker URL. Compose includes the two API services, default and recovery workers, and a singleton Beat/outbox publisher. Run only one Beat instance to avoid duplicate periodic scans; recovery and transition handling remain idempotent if tasks are delivered more than once. The frontend does not own business state. There are no separate domain microservices, Kafka, RabbitMQ, or Kubernetes requirements.

## Design choices and trade-offs

- **Modular monolith vs. microservices:** one database transaction can protect inventory counters and reservation state without distributed transactions. Module boundaries are enough for this assessment's scale.
- **PostgreSQL locks vs. Redis locks:** row locks and constraints protect authoritative stock across both replicas and remain meaningful after Redis loss. Redis locks would not protect the source of truth.
- **Saga vs. one long transaction:** provider calls have uncertain latency and outcomes. A persisted saga allows short transactions and restart recovery, at the cost of explicit state transitions and compensation.
- **Bounded exact search vs. greedy allocation:** the item/node problem is combinatorial. A deterministic branch-and-bound search can optimize the primary shipment-count objective for manageable cases while enforcing a time/node budget; it must report when it falls back and must not advertise optimality after early termination.

## Allocation optimization (implemented in Phase 4)

Each eligible active fulfilment node is a candidate shipment, with per-SKU capacity `available_qty - safety_stock_qty`. The pure engine solves the requested SKU quantities as a node subset with split allocations allowed. It scores subsets lexicographically: minimize nodes, then sum customer-to-node Haversine distances. If the customer or any candidate node lacks coordinates, it reports distance unavailable, chooses deterministically by node code for equal shipment count, and does not claim overall optimality.

Seed the incumbent with a separate nearest-node-per-SKU greedy baseline. The branch-and-bound enumerates deterministic node subsets, computes a feasible split assignment for each subset, and prunes with capacity and distance lower bounds. It does not memoize mutable state.

The default limits are 50,000 expanded states or 100 ms (`ALLOCATION_MAX_STATES`, `ALLOCATION_MAX_SECONDS`). The result keeps the best feasible incumbent. It records termination reason, exact proof flags, and explicit `greedy_fallback` when limits are reached before improvement. Infeasibility is returned only when the independent per-SKU greedy feasibility check proves total eligible capacity is short.

`harness/allocation_benchmarks/run_benchmarks.py` compares the nearest-node-per-SKU baseline with the optimizer over 25 deterministic synthetic cases (1, 5, 10, 25, 50 SKUs × five capacity distributions). It writes measured shipments, distance, elapsed time, search states, feasibility and proof/termination flags to `benchmark_results.json`. These results are synthetic and are not production performance claims.

## Scope limitations

The repository contains Phases 1–4, including the bounded optimizer. Production payment integration remains future work. SQLite results do not establish PostgreSQL row-lock correctness; run the PostgreSQL concurrency and live two-replica suites before claiming those properties have been verified. `/health/` checks PostgreSQL and broker reachability, while Compose health checks still need a live stack run to verify runtime readiness.
