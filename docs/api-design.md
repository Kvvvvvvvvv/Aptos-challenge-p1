# API design

This document describes the implemented Phase 1–2 inventory and reservation API. Checkout, orders, payments, and allocation endpoints are future work. JSON timestamps are timezone-aware ISO-8601 values; quantities are positive integers.

## Shared write rules

- `POST` endpoints require an `Idempotency-Key` with 1–255 characters.
- The persistent key scope is client ID, HTTP method, request path, and key. `X-Client-ID` identifies anonymous assessment clients; without it the scope is `anonymous`.
- The server hashes canonical JSON. Same key and same request replay the saved response; same scoped key with a different request returns `409 Conflict`.
- PostgreSQL uniqueness and row locks arbitrate requests across replicas. Redis is only the Celery broker.
- Errors use `{ "error": { "code": "...", "message": "...", "request_id": "...", "details": {} } }` where applicable. Validation failures before an operation is accepted do not leave an incomplete idempotency record.

## Readiness

### `GET /health/`

Returns `200` only when PostgreSQL and the Redis broker can be reached. Dependency failure returns `503` with the unavailable dependency identified.

## Inventory reads

### `GET /api/inventory/`

Returns inventory rows with node and SKU labels. Optional filters: `sku_code`, `fulfilment_node_code`.

### `GET /api/inventory/{id}/`

Returns one inventory row or `404`. Inventory counters include the protected safety-stock quantity; clients must not interpret all `available_qty` as reservable.

## Reservation creation

### `POST /api/reservations/`

Creates a durable `PENDING` reservation and outbox work item. The worker atomically allocates all requested lines across active nodes or changes the reservation to `REJECTED`. On success, it activates a five-minute hold. The documented async `202` workflow is retained so the saved response remains stable while the resource advances.

Headers: `Idempotency-Key: <key>`; optional `X-Client-ID: <client>`.

Request:

```json
{
  "customer_id": "customer-123",
  "items": [
    { "sku_code": "SKU-001", "quantity": 2 },
    { "sku_code": "SKU-014", "quantity": 1 }
  ],
  "fulfilment_preferences": { "node_ids": [12, 27] }
}
```

`customer_id` and nonempty `items` are required. Duplicate SKU lines are consolidated before hashing and persistence. `fulfilment_preferences` may be omitted; if `node_ids` is supplied, each must identify a unique active node. Unknown/inactive SKU or node returns `422`; malformed data or missing idempotency key returns `400`.

Success: `202 Accepted`:

```json
{
  "id": "c2211ff4-5d7d-4a13-93d0-ea20bdf41352",
  "status": "PENDING",
  "status_url": "/api/reservations/c2211ff4-5d7d-4a13-93d0-ea20bdf41352/"
}
```

The initial response has no expiry or allocation because no stock has been held yet. A matching retry receives the original 202 response even after the worker completes. Insufficient stock is an asynchronous terminal `REJECTED` state with `failure_code=INSUFFICIENT_STOCK`; there is no partial hold. Same scoped key with a different canonical request returns `409`.

## Reservation reads and listing

### `GET /api/reservations/{id}/`

Returns `200` or `404`. Example after activation:

```json
{
  "id": "c2211ff4-5d7d-4a13-93d0-ea20bdf41352",
  "customer_id": "customer-123",
  "status": "ACTIVE",
  "created_at": "2026-12-08T12:00:00Z",
  "held_at": "2026-12-08T12:00:02Z",
  "expires_at": "2026-12-08T12:05:02Z",
  "remaining_hold_seconds": 298,
  "items": [
    {
      "sku_code": "SKU-001",
      "quantity": 2,
      "allocations": [
        { "fulfilment_node_id": 12, "fulfilment_node_code": "WH-001", "quantity": 2 }
      ]
    }
  ]
}
```

`remaining_hold_seconds` is `null` outside `ACTIVE`; it is computed against the database clock for an active hold. The stored status remains `ACTIVE` until the expiry transaction commits.

### `GET /api/reservations/`

Returns a page with `count`, `next`, `previous`, and `results`. Filters: `status`, `customer_id`, `created_after`, and `created_before` (ISO date or ISO-8601 datetime). Ordering values: `created_at`, `-created_at`, `expires_at`, `-expires_at`, `status`, `-status`. Default page size is 25; `page_size` is capped at 100. Invalid filters return `400`.

## Cancellation

### `POST /api/reservations/{id}/cancel/`

Requires `Idempotency-Key`. It accepts an empty JSON object or no body. The reservation row is locked; only an unexpired `ACTIVE` reservation can be cancelled. The inventory service releases all allocations, writes unique movement records, changes the state to `CANCELLED`, and records an audit event in one transaction. A repeated same-key request replays the saved result; a new key against an already cancelled reservation returns the same `CANCELLED` state without another stock release.

Success: `200 OK`:

```json
{ "id": "c2211ff4-5d7d-4a13-93d0-ea20bdf41352", "status": "CANCELLED" }
```

Expired reservations return `410 RESERVATION_EXPIRED`; pending, checkout-owned, confirmed, or otherwise non-cancellable reservations return `409 RESERVATION_NOT_CANCELLABLE`; missing reservations return `404`.

## Lifecycle and worker behavior

Implemented transitions are `PENDING → ACTIVE`, `PENDING → REJECTED`, `ACTIVE → CANCELLED`, `ACTIVE → EXPIRED`, and `ACTIVE → CHECKOUT_PENDING`. The latter is a service-layer ownership transition only; no checkout API or payment work exists yet. `CHECKOUT_PENDING` is not selected by the expiry worker.

Celery Beat dispatches PostgreSQL outbox events every two seconds and scans due `ACTIVE` reservations every five seconds. Expiry workers use `FOR UPDATE SKIP LOCKED`; the release service rechecks current status and `expires_at <= database_now` before changing inventory. Task delivery is retryable and movement keys make repeat execution harmless.

## Future endpoints

Checkout, order, payment, and allocation endpoints from the architecture proposal are not implemented in this phase.
