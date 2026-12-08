# Failure handling and recovery

This document describes the Phase 1–3 inventory, reservation, and checkout behavior implemented in the repository. PostgreSQL remains authoritative. Redis/Celery messages may be delayed, duplicated, or lost; a message alone never proves a business transition committed.

## Implemented paths

| Situation | Persisted behavior | Retry / client result |
|---|---|---|
| Malformed request, unknown SKU, inactive/unknown node, or missing idempotency key | No reservation is created; validation occurs before claiming a key | `400` or `422`; corrected requests can be retried |
| Same scoped idempotency key and same request | One idempotency row and reservation/outbox transaction; original response is stored | Return the original `202` create or final cancellation response |
| Same scoped key with a changed request | Existing row is unchanged; operation is not executed again | `409 Conflict` |
| Concurrent duplicate create/cancel through replicas | PostgreSQL unique constraint and row locks select one winner | Other request receives the saved response; stock moves once |
| Worker cannot satisfy all requested quantities above safety stock | Inventory transaction rolls back; reservation becomes `REJECTED`; audit event and failure code are stored | Client keeps the original create `202` and reads `REJECTED` from the resource endpoint |
| Reservation worker exits while processing | Uncommitted database changes roll back; late acknowledgement/reject-on-worker-loss enables redelivery | Transient DB errors retry; recovery scan requeues stale `PENDING` work after its lease expires |
| Expiry scan is delayed or duplicated | A periodic PostgreSQL scan selects due `ACTIVE` rows with `FOR UPDATE SKIP LOCKED`; release service rechecks status and DB time | Repeated scans no-op once the reservation is terminal; release movement and audit event are unique |
| Cancellation races expiry | Reservation row lock serializes the transitions; cancellation checks expiry again under lock | Exactly one transition releases the allocation; expired reservations return `410` to cancellation |
| Cancellation is repeated | Already-cancelled reservation returns `CANCELLED` without inventory changes | Same key replays its stored `200`; new key also cannot release twice |
| Reservation enters `CHECKOUT_PENDING` | Checkout saga owns the hold; expiry and customer cancellation do not release it | Payment processing continues or reconciliation/manual review retains the stock |
| Provider returns `SUCCEEDED` but API response is lost | Mock provider ledger retains the result under the stable provider idempotency key | Retry/reconciliation finds the original result; inventory confirmation and order creation commit once |
| Provider definitively declines | Payment and saga state commit as declined/compensation pending before inventory release | Compensation releases stock once and marks the reservation `COMPENSATED`; no order is created |
| Provider returns or times out with `UNKNOWN` | Payment and saga record unknown; inventory remains reserved in `CHECKOUT_PENDING` | Reconciliation polls by stable reference/key using exponential backoff |
| Unknown outcome exceeds retry threshold | Saga enters `MANUAL_REVIEW`; the reservation remains checkout-owned and inventory remains reserved | Requires explicit operational resolution; no automatic release occurs |
| Worker dies before provider call | Saga lease remains persisted until expiry | Recovery scan claims the saga and starts/resumes the payment request |
| Worker dies after provider success, before local update | Provider ledger has the stable-key result while local payment may remain pending | Recovered worker calls/looks up with the same key and continues without a second provider transaction |
| Worker dies during sale confirmation or compensation | The local transaction rolls back order, counters, movements, and state together | Lease recovery repeats the complete idempotent transition |
| Two workers claim one saga | PostgreSQL row lock and lease owner allow one current worker | A stale owner is fenced from committing a result |
| Same checkout key is repeated | Idempotency record replays the original accepted response | No second saga or payment intent is created |
| Different key targets an already checked-out reservation | Unique saga-per-reservation constraint and locked reservation reject the request | `409 CHECKOUT_ALREADY_STARTED` |
| Inventory/audit write fails inside a stock transition | The enclosing PostgreSQL transaction rolls back counters, movements, reservation status, and audit together | A safe task retry can retry the entire operation |
| Redis/broker or PostgreSQL is unavailable | Business state remains in PostgreSQL; uncommitted changes do not commit | API readiness returns `503`; outbox publication and scheduled scans resume when dependencies return |

## Reservation states

Implemented transitions:

```mermaid
stateDiagram-v2
    [*] --> PENDING: accepted with durable outbox event
    PENDING --> ACTIVE: all requested stock held
    PENDING --> REJECTED: stock unavailable
    ACTIVE --> CANCELLED: customer cancellation
    ACTIVE --> EXPIRED: five-minute hold elapsed
    ACTIVE --> CHECKOUT_PENDING: explicit service-layer handoff
```

Checkout transitions:

```mermaid
stateDiagram-v2
    [*] --> STARTED
    STARTED --> PAYMENT_PENDING
    PAYMENT_PENDING --> PAYMENT_SUCCEEDED
    PAYMENT_PENDING --> PAYMENT_FAILED
    PAYMENT_PENDING --> PAYMENT_UNKNOWN
    PAYMENT_UNKNOWN --> PAYMENT_SUCCEEDED
    PAYMENT_UNKNOWN --> PAYMENT_FAILED
    PAYMENT_UNKNOWN --> MANUAL_REVIEW
    PAYMENT_SUCCEEDED --> INVENTORY_CONFIRM_PENDING
    INVENTORY_CONFIRM_PENDING --> COMPLETED
    PAYMENT_FAILED --> COMPENSATION_PENDING
    COMPENSATION_PENDING --> COMPENSATED
```

An unknown payment never enters compensation. Both `PAYMENT_UNKNOWN` and `MANUAL_REVIEW` retain the `CHECKOUT_PENDING` reservation and its inventory.

## Celery delivery

- The default worker handles reservation holds and expiry tasks. Reservation hold and expiry tasks use late acknowledgement, worker-loss rejection, and bounded retries for database operational/interface errors.
- Celery Beat publishes unpublished outbox rows every two seconds and scans due active reservations every five seconds.
- A recovery-queue task scans stale `PENDING` reservations every fifteen seconds. It locks the reservation and idempotency row, checks the processing lease with the database clock, and writes another outbox event if work is still unclaimed.
- A recovery-queue task scans recoverable checkout sagas every fifteen seconds. It fences work with persisted lease tokens and writes an outbox event for a worker to resume the saga.
- Task retries and duplicate delivery are safe because reservation state is locked and inventory movements have deterministic unique operation keys.

## Known limitations

- Persistent Celery Beat schedule state is not configured; schedules are declared in code and run from one Beat container in Compose.
- Authentication, client ownership checks, API rate limits, idempotency-record retention cleanup, and operator alerting are not implemented.
- The stale-pending recovery task has no operator-facing retry/dead-letter dashboard. A repeated non-transient programming error can leave work pending and repeatedly requeued.
- No production payment provider, manual-review operator endpoint, provider webhook, or admin resolution workflow is included. The payment provider is a deterministic test mock backed by a local database ledger.
- Run the PostgreSQL concurrency suite and live two-replica HTTP test before treating cross-replica behavior as verified. SQLite skips row-lock tests.
