# API design

Phase 1 implements inventory reads and reservation create/read from this contract. Checkout, order, payment, and allocation endpoints below remain proposed and are not implemented. All timestamps are ISO 8601 UTC strings. Quantities are positive integers. Money is represented as integer minor units plus an ISO 4217 currency code; never use floating-point money.

## Shared rules

- JSON requests/responses use `application/json`.
- Every write operation requires `Idempotency-Key` (opaque printable value, 1–255 characters). Missing key returns `400`. Scope keys by authenticated client/tenant (or a documented assessment client identity), method, and normalized route; compare a canonical request hash.
- Same key and same request replays the exact original accepted status/body. An in-progress repeat returns the same stable `202 Accepted` and resource reference. The resource GET endpoint reports progress and terminal state. Same key with a different payload or route returns `409 Conflict`.
- Idempotency is required for `POST /api/reservations` and `POST /api/checkout`. GET endpoints are read-only and do not require it.
- Common errors use `{ "error": { "code": "...", "message": "...", "request_id": "...", "details": {} } }`. Avoid returning provider secrets or internal traces.
- Pagination and authentication are intentionally omitted from this assessment contract; add them before exposing to real customers.

## `POST /api/reservations`

Start an all-or-nothing reservation operation. The API creates a `PENDING` resource and durable work item, returning a stable acceptance response. A worker either creates the five-minute hold or marks the resource `REJECTED`; clients poll the reservation resource. The worker chooses fulfilment nodes if omitted, or validates requested node assignments if provided. Node choice must satisfy safety stock.

Headers: `Idempotency-Key: <key>`

Request:

```json
{
  "customer_ref": "customer-123",
  "items": [
    { "sku": "SKU-001", "quantity": 2 },
    { "sku": "SKU-014", "quantity": 1 }
  ],
  "fulfilment_preferences": {
    "node_ids": [12, 27]
  }
}
```

`customer_ref` and `fulfilment_preferences` may be omitted. `items` must be nonempty; SKU must be known; each quantity must be an integer > 0; duplicate SKU lines should be consolidated before hashing/processing. Unknown nodes/SKUs, inactive nodes, or insufficient stock above safety stock fail without partial holds.

Success: `202 Accepted` for the reservation operation. Same-key repeats replay the exact saved `202` response/body, including while the worker is still processing. Final operation state is obtained from `GET /api/reservations/{id}`.

```json
{
  "id": "c2211ff4-5d7d-4a13-93d0-ea20bdf41352",
  "status": "PENDING",
  "status_url": "/api/reservations/c2211ff4-5d7d-4a13-93d0-ea20bdf41352"
}
```

Status codes: `202` operation accepted; `400` missing key/invalid body; `409` idempotency conflict; `422` syntactically valid but unknown SKU/node/preferences when validated synchronously; `503` retryable database unavailability. Insufficient stock discovered by the worker becomes a terminal `REJECTED` reservation state, not a partial hold or changed replay body.

## `GET /api/reservations/{id}`

Request: no body. Response `200`:

```json
{
  "id": "c2211ff4-5d7d-4a13-93d0-ea20bdf41352",
  "status": "ACTIVE",
  "created_at": "2026-12-08T12:00:00Z",
  "held_at": "2026-12-08T12:00:02Z",
  "expires_at": "2026-12-08T12:05:02Z",
  "items": [
    { "sku": "SKU-001", "quantity": 2, "fulfilment_node_id": 12 }
  ]
}
```

While work is pending, return status `PENDING` with no `held_at`/`expires_at`. A rejected operation returns `REJECTED` with a stable error code and no held lines. Status codes: `200`; `404` missing or not visible to caller. The server may report an active reservation as expired by deriving expiry from `expires_at` even if the background transition is late, but must not claim its stock-release movement occurred until that transaction commits. No idempotency header is needed.

## `POST /api/checkout`

Start a persisted checkout saga for an active reservation. The reservation must be unexpired according to the database clock at the commit that changes its state. Payment and allocation continue asynchronously; do not hold a database transaction open across provider calls.

Headers: `Idempotency-Key: <key>`

Request:

```json
{
  "reservation_id": "c2211ff4-5d7d-4a13-93d0-ea20bdf41352",
  "payment_method_token": "mock-token-abc"
}
```

The token is a mock-provider token only; do not accept/store raw card data. Required reservation must be active, owned/visible to the caller, and not expired. Payment amount/currency are calculated from persisted reservation snapshots, not client-supplied totals.

Success: `202 Accepted` with a stable order and saga reference; duplicate same-key calls return the same response, including while processing.

```json
{
  "order_id": "c3f0331d-8b6d-4bf5-9852-0ce9fc182ab1",
  "saga_id": "0b9e5f4b-c607-44b9-b08c-17afdf7f98a3",
  "status": "PROCESSING",
  "status_url": "/api/orders/c3f0331d-8b6d-4bf5-9852-0ce9fc182ab1"
}
```

Status codes: `202`; `400` missing key/invalid body; `404` reservation not found/visible; `409` key/body conflict, inactive reservation, or already checked-out reservation; `410` expired reservation; `503` temporary database unavailability. Provider decline/timeout are asynchronous saga outcomes, not HTTP errors from this initiation call.

## `GET /api/orders/{id}`

Request: no body. Response `200`:

```json
{
  "id": "c3f0331d-8b6d-4bf5-9852-0ce9fc182ab1",
  "reservation_id": "c2211ff4-5d7d-4a13-93d0-ea20bdf41352",
  "status": "PAYMENT_REVIEW",
  "saga": { "state": "PAYMENT_UNKNOWN", "updated_at": "2026-12-08T12:01:10Z" },
  "payment": { "id": "fd75eb0b-91a0-4e66-8de6-d2d04e0a7ea1", "status": "UNKNOWN" },
  "items": [],
  "total_minor": 4497,
  "currency": "USD"
}
```

Items may be empty until allocated; the response must make processing state clear. Status codes: `200`, `404`. No idempotency header is needed.

## `GET /api/payments/{id}`

Request: no body. Response `200`:

```json
{
  "id": "fd75eb0b-91a0-4e66-8de6-d2d04e0a7ea1",
  "order_id": "c3f0331d-8b6d-4bf5-9852-0ce9fc182ab1",
  "status": "RECONCILIATION_REQUIRED",
  "amount_minor": 4497,
  "currency": "USD",
  "provider_reference": null,
  "last_checked_at": "2026-12-08T12:01:10Z"
}
```

Only expose sanitized provider status/reference. Never return payment tokens, credentials, or raw provider payload. Status codes: `200`, `404`. This GET reports stored state and does not synchronously charge or reconcile; no idempotency header is needed.

## `GET /api/allocation/explain/{order_id}`

Read-only explanation for an order's assigned lines and search result. Response `200`:

```json
{
  "order_id": "c3f0331d-8b6d-4bf5-9852-0ce9fc182ab1",
  "status": "FEASIBLE",
  "optimality": "PROVEN_OPTIMAL",
  "objective": { "shipments": 2, "distance_meters": 18400 },
  "search": { "algorithm": "BOUNDED_BRANCH_AND_BOUND", "visited_nodes": 412,
    "limit": 50000, "elapsed_ms": 34 },
  "assignments": [
    { "fulfilment_node_id": 12, "distance_meters": 7200,
      "items": [{ "sku": "SKU-001", "quantity": 2 }] },
    { "fulfilment_node_id": 31, "distance_meters": 11200,
      "items": [{ "sku": "SKU-014", "quantity": 1 }] }
  ]
}
```

`optimality` may be `PROVEN_OPTIMAL` only when all branches not eliminated by sound lower bounds have been exhausted; otherwise it must be `NOT_PROVEN_LIMIT_REACHED`, even if it returns a feasible incumbent. Search configuration and distance source/version should be included when available so a result can be explained later. Do not expose another customer's order details. Status codes: `200`, `404`; no idempotency header is needed.

## OpenAPI notes

Define reusable schemas for errors, money, timestamps, and idempotency headers in drf-spectacular. Enumerate accepted statuses and document which operations return stable resources asynchronously. Idempotency conflict details should distinguish `KEY_REUSED_WITH_DIFFERENT_REQUEST` from domain conflicts such as `RESERVATION_EXPIRED` and `INSUFFICIENT_STOCK`.
