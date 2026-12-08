# System architecture

## Goals and scope

This design targets the assessment workload: five warehouses, 200 store backrooms, and 50 scarce SKUs. It is a modular monolith: one Django REST Framework application, deployed as two replicas, backed by one PostgreSQL database. Celery workers perform delayed expiry and recovery work. Redis carries Celery messages only. A mock payment provider is an external dependency and is not called inside a database transaction.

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
    Pay[Mock payment provider]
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

1. `POST /api/checkout` validates an active, unexpired reservation and atomically changes it to `CHECKOUT_PENDING` while creating an order shell and persisted checkout saga. This is a deliberate transition from the five-minute cart hold to a saga-owned hold: the original `expires_at` remains exactly five minutes after reservation creation, but expiry scanning only releases `ACTIVE` cart holds. A checkout started before expiry can keep stock held while payment is `UNKNOWN`, as required. It returns `202 Accepted` with a stable order/saga identifier.
2. A durable outbox event causes a Celery worker to claim the next saga step using a lease and row lock. The worker persists its intent before calling the mock provider.
3. The provider call uses a stable provider idempotency key derived from the payment record. No PostgreSQL transaction is held during the network call.
4. A definitive decline moves the saga to compensation. A success is persisted and proceeds to allocation/order confirmation. A timeout is `UNKNOWN`; the payment state and saga are retained, the reservation remains held, and reconciliation queries the provider before proceeding.
5. Allocation is computed from a snapshot of eligible inventory and distances. A reservation initially holds real node/SKU units; checkout may move this reservation's own held quantities between nodes while also considering additional sellable units. On commit, source and destination rows are locked and revalidated, and the transfer is atomic. If the snapshot is stale, the attempt is recomputed within its search limit; failure to find a feasible allocation invokes the documented compensation policy.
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
| `allocation` | Deterministic bounded set-cover-style allocation proposal and explanation. Does not directly mutate stock. |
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
    MP[Mock payment provider]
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

Both Django replicas use the same `POSTGRES_HOST`, database, user, and password and the same Redis broker URL. The current Compose foundation has the two API services and two worker queues; a singleton Beat/outbox-publisher process is a required deployment addition before expiry/recovery jobs are operational. A scheduler leader/lease or one-replica deployment must prevent duplicate Beat schedules; duplicate task delivery is still safe by design. The frontend does not own business state. There are no separate domain microservices, Kafka, RabbitMQ, or Kubernetes requirements.

## Design choices and trade-offs

- **Modular monolith vs. microservices:** one database transaction can protect inventory counters and reservation state without distributed transactions. Module boundaries are enough for this assessment's scale.
- **PostgreSQL locks vs. Redis locks:** row locks and constraints protect authoritative stock across both replicas and remain meaningful after Redis loss. Redis locks would not protect the source of truth.
- **Saga vs. one long transaction:** provider calls have uncertain latency and outcomes. A persisted saga allows short transactions and restart recovery, at the cost of explicit state transitions and compensation.
- **Bounded exact search vs. greedy allocation:** the item/node problem is combinatorial. A deterministic branch-and-bound search can optimize the primary shipment-count objective for manageable cases while enforcing a time/node budget; it must report when it falls back and must not advertise optimality after early termination.

## Allocation search proposal

Treat each eligible fulfilment node as a candidate shipment. For a customer request, form a demand vector by SKU and a capacity vector per node (`available_qty - safety_stock_qty`, or the checkout-held quantity assigned to that reservation). A feasible solution assigns all demand across selected nodes without exceeding any per-SKU capacity. Score solutions lexicographically: first minimize the number of nodes used (shipments), then minimize the sum of customer-to-node routing distances for those used nodes. Distances are a versioned input snapshot; missing distances use a documented high penalty or exclude the node.

Seed the incumbent with a deterministic greedy packing baseline (choose nodes with useful multi-SKU coverage, then distance tie-breaks). Continue with branch-and-bound over the most constrained remaining SKU and its eligible nodes, exploring integer quantities that fit residual demand/capacity. Prune when remaining candidates cannot satisfy a SKU, when the lower bound on additional nodes exceeds the incumbent shipment count, or when the current shipment count already exceeds the incumbent. When shipment lower bounds tie, prune branches whose minimum possible distance cannot beat the incumbent. Memoize equivalent residual-demand/residual-capacity states only within the bounded search.

For the assessment profile, start with a hard cap of 50,000 expanded states or 100 ms per request (whichever is reached first), configurable for the harness. Keep the best feasible incumbent found. If the search proves no feasible allocation, return infeasible; if it reaches its bound with an incumbent, return that incumbent tagged `NOT_PROVEN_LIMIT_REACHED`; if no incumbent exists, fail allocation and follow the payment compensation policy. The initial greedy solution is a useful feasible fallback, but is never labeled optimal unless the search exhausts all unpruned candidates.

Compare against a fixed nearest-node-per-item greedy baseline using identical generated demand, capacities, safety stock, and distances. Record shipment count, total distance, feasibility, search states, elapsed time, and proof/limit status over repeated seeded scenarios. The search can beat greedy by considering shared multi-SKU node coverage and alternative placements; it is not guaranteed to win on every instance. Report measured medians/percentiles and any regressions in the harness before claiming an improvement.

## Scope limitations

These documents specify intended behavior; the current codebase is still a scaffold. No database models, task implementations, provider, scheduler, outbox publisher, allocation code, or recovery guarantees exist yet. The current `/health/` endpoint indicates HTTP process availability, not database or broker readiness.
