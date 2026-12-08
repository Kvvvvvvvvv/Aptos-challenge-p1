# Failure handling and recovery

This document describes the Phase 1–2 reservation and inventory behavior implemented in the repository. PostgreSQL remains authoritative. Redis/Celery messages may be delayed, duplicated, or lost; a message alone never proves a reservation transition committed.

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
| Reservation enters `CHECKOUT_PENDING` | It is no longer eligible for expiry or cancellation | Stock remains reserved; checkout processing is not implemented in this phase |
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

`CHECKOUT_PENDING` is a Phase 3 boundary only. Payment, order confirmation, compensation, and post-checkout recovery are not implemented.

## Celery delivery

- The default worker handles reservation holds and expiry tasks. Reservation hold and expiry tasks use late acknowledgement, worker-loss rejection, and bounded retries for database operational/interface errors.
- Celery Beat publishes unpublished outbox rows every two seconds and scans due active reservations every five seconds.
- A recovery-queue task scans stale `PENDING` reservations every fifteen seconds. It locks the reservation and idempotency row, checks the processing lease with the database clock, and writes another outbox event if work is still unclaimed.
- Task retries and duplicate delivery are safe because reservation state is locked and inventory movements have deterministic unique operation keys.

## Known limitations

- Persistent Celery Beat schedule state is not configured; schedules are declared in code and run from one Beat container in Compose.
- Authentication, client ownership checks, API rate limits, idempotency-record retention cleanup, and operator alerting are not implemented.
- The stale-pending recovery task has no operator-facing retry/dead-letter dashboard. A repeated non-transient programming error can leave work pending and repeatedly requeued.
- Checkout/payment saga recovery and compensation are not implemented.
- Run the PostgreSQL concurrency suite and live two-replica HTTP test before treating cross-replica behavior as verified. SQLite skips row-lock tests.
