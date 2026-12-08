# API design

This document describes the implemented inventory, reservation, and checkout APIs. Timestamps are timezone-aware ISO-8601 values. Quantities are positive integers.

## Shared write rules

- Every `POST` endpoint requires `Idempotency-Key` with 1–255 characters.
- Persistent request scope includes client ID, method, path, and key. Anonymous assessment clients should send `X-Client-ID`; checkout uses that value to verify the reservation's `customer_id`.
- Canonical request hashes replay the saved response for a matching key and return `409` if the same scoped key is reused with a different request.
- PostgreSQL uniqueness and row locks arbitrate operations across replicas. Redis is only the Celery broker.
- Errors use `{ "error": { "code": "...", "message": "...", "request_id": "...", "details": {} } }` where applicable.

## Readiness and inventory

### `GET /health/`

Returns `200` only when PostgreSQL and the Redis broker can be reached. Dependency failure returns `503`.

### `GET /api/inventory/` and `GET /api/inventory/{id}/`

Return stock rows and node/SKU labels. The list accepts `sku_code` and `fulfilment_node_code` filters. `available_qty` includes protected safety stock and is not wholly reservable.

## Reservations

### `POST /api/reservations/`

Creates a durable `PENDING` reservation and outbox work item. A worker holds all requested quantities across active nodes or rejects the whole reservation; success activates a five-minute hold.

Headers: `Idempotency-Key`; optional `X-Client-ID`.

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

Returns `202 Accepted` with a stable response:

```json
{
  "id": "c2211ff4-5d7d-4a13-93d0-ea20bdf41352",
  "status": "PENDING",
  "status_url": "/api/reservations/c2211ff4-5d7d-4a13-93d0-ea20bdf41352/"
}
```

Duplicate SKU lines are consolidated. Optional `customer_location` has WGS84 `latitude` and `longitude` decimal values; omit it to disable distance optimization. Invalid SKU/node returns `422`; malformed data or missing idempotency key returns `400`. Insufficient stock becomes `REJECTED`; no partial stock is held. Allocation runs against a snapshot, then revalidates selected inventory rows under deterministic PostgreSQL row locks.

### `GET /api/reservations/{id}/` and `GET /api/reservations/`

Detail returns customer, status, requested lines, allocations, timestamps, and remaining hold seconds while `ACTIVE`. Listing is paginated (25 by default, maximum 100) and accepts `status`, `customer_id`, `created_after`, `created_before`, and ordering (`created_at`, `-created_at`, `expires_at`, `-expires_at`, `status`, `-status`).

### `POST /api/reservations/{id}/cancel/`

Requires `Idempotency-Key`; accepts an empty JSON object or no body. Only an unexpired `ACTIVE` reservation can be cancelled. Release movements, stock counters, and `CANCELLED` state commit atomically. It returns `410` for expired reservations and `409` for other non-cancellable states.

## Checkout

### `POST /api/checkout/`

Requires `Idempotency-Key` and `X-Client-ID` matching the reservation's `customer_id` (or an authenticated user's ID matching it). It validates an unexpired `ACTIVE` reservation, then atomically moves it to `CHECKOUT_PENDING`, creates a saga and payment intent, stores the stable `202` response, and writes an outbox task.

```json
{ "reservation_id": "c2211ff4-5d7d-4a13-93d0-ea20bdf41352" }
```

```json
{
  "checkout_id": "6a03f7c4-9ee8-4b2e-8eaa-b171a14af936",
  "reservation_id": "c2211ff4-5d7d-4a13-93d0-ea20bdf41352",
  "status": "STARTED",
  "status_url": "/api/checkout/6a03f7c4-9ee8-4b2e-8eaa-b171a14af936/"
}
```

The reservation has one saga maximum, enforced by a unique one-to-one relation. A different idempotency key cannot start a second saga and returns `409`. Ownership mismatch returns `403`; expired reservations return `410`; inactive reservations return `409`. A reservation with multiple currencies is rejected. The amount is calculated from the immutable reservation item price snapshots (`unit_price_minor × requested_quantity`) and stored as a decimal amount.

### `GET /api/checkout/{checkout_id}/`

Requires the matching `X-Client-ID` or authenticated user identity. It returns checkout ID, reservation ID, saga status, payment status, order ID if created, failure reason, and timestamps. It does not expose provider payloads or sensitive credentials.

### `GET /api/orders/{order_id}/allocation-explanation/`

Requires `X-Client-ID` matching the order's customer ID. Returns selected nodes, per-SKU allocation quantities, shipment count, distance when known, greedy baseline comparison, search states, elapsed time, termination reason, and separate shipment-count/full optimality proof flags. Unknown order, wrong customer, or missing plan returns `404`.

## Saga and payment outcomes

The saga uses `STARTED`, `PAYMENT_PENDING`, `PAYMENT_UNKNOWN`, `PAYMENT_SUCCEEDED`, `PAYMENT_FAILED`, `INVENTORY_CONFIRM_PENDING`, `COMPLETED`, `COMPENSATION_PENDING`, `COMPENSATED`, and `MANUAL_REVIEW` states. A deterministic local mock provider produces success (80%), decline (15%), or an initially unknown result (5%). Tests inject outcomes and do not rely on randomness.

Provider calls happen after the intent transaction commits. Stable provider idempotency keys prevent duplicate charges. Success confirms the reservation's existing allocations and creates one order atomically. A decline releases the held stock and marks the reservation `COMPENSATED`. Unknown payment remains `UNKNOWN`, retains inventory, and schedules reconciliation with exponential backoff. Exhausting the configured retry limit moves the saga to `MANUAL_REVIEW` and retains stock.

The mock provider's own result ledger is a separate PostgreSQL table to simulate lookup after a process restart. It is test infrastructure, not an external payment integration. No card or bank credentials are stored.

## Background processing

Celery Beat publishes due outbox rows every two seconds and scans checkout sagas every fifteen seconds. Workers claim saga leases in PostgreSQL. Expired leases are reclaimed with `FOR UPDATE SKIP LOCKED`; task delivery can repeat without duplicating orders, provider transactions, or stock movements. The recovery process uses persisted saga/payment state, not Redis as business truth.
