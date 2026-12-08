# Failure handling and recovery

This matrix describes intended persisted behavior. Workers use short transactions, stable action identifiers, conditional state changes, and bounded retries. Database state is authoritative; a Celery message by itself is never proof that a transition occurred.

## Failure matrix

| Failure | Persisted state at failure | Compensation | Retry / reconciliation | Expected final state |
|---|---|---|---|---|
| Reservation syntax validation fails | No operation resource or hold is created; API records/replays the final validation response for the key | None | Replay the same response; client must use a new key for a materially changed request | No reservation; counters unchanged |
| Reservation worker cannot obtain all requested stock | `PENDING` reservation becomes `REJECTED`; no movement or partial hold commits | None | Repeated task observes terminal state; client reads final state from GET while POST retries replay the initial `202` | No partial reservation; counters unchanged |
| Reservation transaction/database error | Transaction rolls back; an idempotency record may remain `PROCESSING` with lease | None unless a committed reservation exists | Retry after backoff; stale idempotency lease can be reclaimed after checking for a committed operation/resource | Either one complete hold or no hold |
| Expiry task runs late | Reservation may remain `ACTIVE` after `expires_at`; stock is still counted reserved | Expiry transaction returns quantities exactly once | Periodic due-reservation scan and duplicate task delivery call the same guarded transition; checkout independently rejects expired hold | Reservation becomes `EXPIRED`; quantities return to available, movement is unique |
| Expiry task is duplicated | First task may already have transitioned reservation | No second release | Later task checks current status and fixed expiry; no-op if terminal | One release movement only |
| Duplicate API request, same key/body | Idempotency row contains operation identity and accepted/final response | None | Replay saved response or same in-progress `202`/operation reference | One logical operation/resource |
| Same idempotency key, different body/route | Existing idempotency row remains unchanged | None | Return `409 Conflict`; do not execute new operation | Original operation only |
| Mock payment declines (assessment rate 15%) | Payment `DECLINED`; saga records decline; reservation still held until compensation | Cancel checkout and release held reservation in a guarded transaction | Retry compensation safely if needed; do not retry charge as a new payment | Order not confirmed; reservation released once; saga terminal failed/cancelled |
| Mock payment request times out (assessment rate 5%, outcome unknown) | Payment `UNKNOWN`; saga `PAYMENT_UNKNOWN`; reservation remains held | None while uncertain | Query provider by stable provider key/reference; retry same-key request only if provider semantics guarantee idempotency; periodic reconciliation | If provider says paid, continue; if provider proves no charge, compensate; otherwise `RECONCILIATION_REQUIRED` and retain hold/manual action |
| Provider confirms payment after initial timeout | Persist `SUCCEEDED` with provider reference | If order can proceed, no compensation. If fulfilment becomes impossible after confirmed charge, issue a separate idempotent refund/void action (future provider capability) | Reconcile repeatedly until definitive; unique provider reference | Saga resumes allocation/order confirmation or enters explicit refund/manual-review path; never silently release stock while charge stands |
| Allocation cannot find a feasible assignment | Saga `ALLOCATION_FAILED`; payment may already be succeeded; reservation stock is still held | Do not silently release paid stock. Keep order/payment visible; if retry cannot resolve, initiate idempotent refund/void and release only after confirmed reversal, or move to `MANUAL_REVIEW` | Recompute from fresh stock a bounded number of times; use provider reconciliation for refund outcome | Fulfilment assigned or explicit manual/refund terminal state; no phantom confirmed order |
| Allocation search exceeds its limit | Search status is `LIMIT_REACHED`; no inventory mutation has occurred | None yet | Return best feasible candidate found and mark non-optimal, or report no candidate and invoke bounded retry/compensation policy | Never claim proven optimum after early stop; no partial stock allocation |
| Order confirmation transaction fails | Saga and reservation retain last committed state; no order confirmation is assumed | None unless a prior order commit exists | Retry a conditional confirmation transaction; verify if confirmation committed before retry | Exactly one order confirmation state and matching stock/payment state |
| Celery worker exits or task is lost | Saga/reservation/outbox state remains in PostgreSQL; lease eventually expires | None merely due to worker loss | Outbox publisher and periodic scanners rediscover unpublished events, due expiries, and stale saga leases; tasks are safe to redeliver | Operation resumes from last committed transition |
| Django replica receives `kill -9` during checkout | Any committed saga/payment/stock step remains; uncommitted transaction rolls back on connection close | Resume/compensate from persisted state, not process memory | Another replica/worker claims stale lease; provider query with stable payment key resolves uncertain network boundary | Same as if worker crashed: either completion or explicit compensation/reconciliation state |
| PostgreSQL temporarily unavailable | No successful write is acknowledged without commit; an external provider call might still have occurred if DB failed after the call | Do not infer provider failure | API returns retryable `503`; worker retries. After payment call/DB outage, reconcile provider by stable key before another charge | Database catches up; payment remains unresolved until provider status is known |
| Redis/broker temporarily unavailable | Committed outbox rows and business state remain in PostgreSQL | None | Publisher retries; periodic DB scans recover tasks not delivered. API writes may proceed if no synchronous broker dependency | Jobs eventually redispatched; no business state lost with Redis |
| Scheduler/Beat unavailable | Expired holds and unfinished sagas remain persisted; expiry may be late | None | Single active scheduler is restored; worker startup/operational recovery scan catches due rows | Expiry and saga work resumes; checkout still validates expiry synchronously |

## Checkout saga states and transitions

Suggested state graph:

```mermaid
stateDiagram-v2
    [*] --> CREATED
    CREATED --> PAYMENT_PENDING
    PAYMENT_PENDING --> PAYMENT_SUCCEEDED
    PAYMENT_PENDING --> PAYMENT_DECLINED
    PAYMENT_PENDING --> PAYMENT_UNKNOWN
    PAYMENT_UNKNOWN --> PAYMENT_SUCCEEDED
    PAYMENT_UNKNOWN --> PAYMENT_DECLINED
    PAYMENT_UNKNOWN --> RECONCILIATION_REQUIRED
    RECONCILIATION_REQUIRED --> PAYMENT_SUCCEEDED
    RECONCILIATION_REQUIRED --> PAYMENT_DECLINED
    PAYMENT_SUCCEEDED --> ALLOCATING
    ALLOCATING --> CONFIRMING: feasible allocation committed
    ALLOCATING --> ALLOCATION_FAILED: no feasible result / limit policy
    PAYMENT_DECLINED --> COMPENSATING
    ALLOCATION_FAILED --> COMPENSATING: only after payment reversal policy
    COMPENSATING --> FAILED
    CONFIRMING --> COMPLETED
    CONFIRMING --> MANUAL_REVIEW
    RECONCILIATION_REQUIRED --> MANUAL_REVIEW
```

Each transition stores the new state, attempt count, next-attempt timestamp/lease, associated payment/order/resource references, and an outbox event in one PostgreSQL transaction. Use compare-and-set predicates on the expected prior state. A task that observes an already advanced or terminal state acknowledges itself without repeating effects.

## Compensation policy

- **Before payment success:** release the active reservation once and mark the order/saga cancelled/failed.
- **Payment unknown:** do not release the hold or mark the order paid/unpaid. Query the provider; keep a visible reconciliation state if the provider remains ambiguous.
- **Payment succeeded, allocation/order failure:** do not release the hold while leaving a charge. Either resume fulfilment, or obtain a confirmed idempotent void/refund and then release inventory. If provider reversal is not part of the assessment mock, use `MANUAL_REVIEW` rather than pretending compensation succeeded.
- **Reservation expiry during checkout:** once checkout has atomically advanced the reservation out of `ACTIVE` while unexpired, expiry must no-op; once expiry won, checkout cannot use that reservation.

Compensation is a new forward transaction with its own idempotency/action key. It does not delete the original payment or inventory history.

## Operational recovery checklist

1. Restore PostgreSQL availability and confirm committed state; do not start with broker state.
2. Start the default and recovery workers and a single active Beat/outbox publisher.
3. Scan stale saga leases, `UNKNOWN`/`RECONCILIATION_REQUIRED` payments, due active reservations, and unpublished outbox events.
4. Reconcile provider status before retrying any payment effect.
5. Reconcile inventory counters to movements/reservation/order state; investigate discrepancies before manual adjustment.
6. Record manual actions with an audit entry and unique movement/action key.

The scaffold currently has no scheduler, outbox publisher, payment provider, saga workers, or recovery implementation, so the matrix is a target behavior and not a claim of tested recovery.
