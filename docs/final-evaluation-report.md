# Aptos P1 — Omnichannel Inventory Reservation & Allocation

> [!IMPORTANT]
> ## **LEVEL 1 (L1) IMPLEMENTATION UPDATE**
>
> **Core L1 flows are implemented and the local regression suite passes.** Reservation holds expire after five minutes; checkout success confirms stock and creates one order; an explicit payment decline compensates the reservation once; and write requests persist idempotency records.
>
> **Latest full local run: 60 passed, 10 skipped.** The suite used SQLite. **PostgreSQL row-lock concurrency and live two-replica checks are still pending** because Docker Engine was unavailable, so cross-replica zero-overselling has not been verified.
>
> **L1 branch:** [`feature/l1-reservation-checkout`](https://github.com/Kvvvvvvvvv/Aptos-challenge-p1/tree/feature/l1-reservation-checkout). This update must be merged before it appears on `main`.

## Project Overview

Aptos P1 is an omnichannel inventory management and order allocation system designed to handle inventory reservations, checkout processing, payment workflows, and intelligent fulfillment allocation across multiple inventory locations.

The implementation focuses on inventory consistency, reliable reservation handling, idempotent API operations, fault-aware checkout orchestration, and shipment optimization.

## Implementation Highlights

### 1. Inventory Management
- Implemented inventory tracking across multiple fulfillment locations.
- Added inventory quantity validation and non-negative stock constraints.
- Implemented safety-stock preservation during reservation operations.
- Added inventory movement tracking and consistency checks.
- Integrated transactional inventory updates.

### 2. Reservation Management
- Implemented the reservation lifecycle, including creation, cancellation, and expiration.
- Configured a five-minute reservation expiry mechanism.
- Added background processing through Celery.
- Implemented reservation-related inventory updates and rollback handling.

### 3. Idempotency
- Implemented idempotency handling for reservation creation, cancellation, and checkout operations.
- Added request-key validation and duplicate-request handling.
- Included protection against conflicting request payloads using the same idempotency key.

### 4. Checkout and Payment Orchestration
- Implemented a persisted checkout saga to coordinate checkout operations.
- Added payment success, decline, and unknown-outcome handling.
- Implemented reconciliation workflows for uncertain payment outcomes.
- Added compensation logic for failed checkout operations.
- Included recovery handling for simulated failure scenarios.

### 5. Intelligent Inventory Allocation
- Implemented an allocation optimizer to reduce the number of shipments.
- Added distance-based optimization as a secondary objective.
- Implemented bounded optimization with execution-time and search-state limits.
- Added allocation explanations and optimization result reporting.
- Benchmarked the optimizer against a greedy allocation baseline using deterministic synthetic datasets.

### 6. Fault Injection and Verification
- Implemented a verification harness for regression testing and runtime checks.
- Added inventory invariant validation.
- Implemented workload monitoring and request-level result classification.
- Added API replica crash-injection support.
- Included checkout recovery and failure-window test scenarios.

## Technology Stack

| Component | Technologies |
|---|---|
| Backend | Python, Django, Django REST Framework |
| Database | PostgreSQL, SQLite |
| Background Processing | Celery, Redis |
| Frontend | React |
| Containerization | Docker, Docker Compose |
| API Documentation | OpenAPI, drf-spectacular |
| Testing | Pytest / Django Test Framework |
| Verification | Custom Python-based testing harness |

## Testing and Validation

The project includes automated backend tests covering inventory operations, reservation lifecycle management, idempotency, checkout orchestration, payment outcomes, compensation workflows, and allocation optimization.

### Local Regression Results

| Metric | Result |
|---|---:|
| Tests Passed | 60 |
| Tests Skipped | 10 |
| Total Tests | 70 |
| Execution Time | 6.61 seconds |
| Django System Check | Passed |
| Migration Consistency Check | Passed |
| OpenAPI Schema Validation | Passed |
| Docker Compose Configuration | Passed |

The regression suite was executed using the SQLite testing configuration.

### Allocation Benchmark

The allocation optimizer was evaluated using 25 deterministic synthetic benchmark cases.

| Metric | Result |
|---|---:|
| Benchmark Cases | 25 |
| SKU Sizes | 1, 5, 10, 25, 50 |
| Cases Improving Over Greedy | 7 |
| Largest Shipment Reduction | 13 → 1 |
| Optimizer Time Limit | 100 ms |

Two larger benchmark cases reached the configured execution-time limit without proving optimality. The optimizer reports this condition rather than incorrectly claiming a globally optimal result.

## Architecture and Engineering Considerations

The implementation incorporates several engineering considerations:

- Transactional inventory operations.
- Idempotent request processing.
- Persisted checkout state transitions.
- Payment reconciliation for unknown outcomes.
- Compensation workflows for failed transactions.
- Background reservation expiry processing.
- Bounded optimization with explicit termination reporting.
- Automated invariant checking and regression testing.

## Current Scope and Limitations

The current implementation uses a mock payment provider for payment workflow validation.

Authentication and tenant-level authorization are not implemented. PostgreSQL-specific concurrency testing, live multi-replica validation, sustained checkout load testing, and actual worker-process termination testing remain to be completed.

The allocation benchmark uses synthetic distance inputs rather than live carrier-route information.

These are identified areas for further validation and development before production deployment.

## Submission Deliverables

The final submission package includes:

- Backend implementation
- Frontend implementation
- Docker Compose configuration
- Database and architecture documentation
- API documentation
- Inventory consistency and failure-handling documentation
- Automated regression test suite
- Verification and fault-injection harness
- Allocation benchmark results
- Design document and supporting documentation

## Conclusion

Aptos P1 brings together inventory reservation, checkout orchestration, payment-state management, and intelligent fulfillment allocation into a single application.

The implementation demonstrates the core workflows through automated testing, deterministic benchmarking, and supporting verification tooling. Particular attention has been given to inventory consistency, idempotent operations, failure handling, and bounded allocation optimization.

The project provides a foundation for a more resilient omnichannel fulfillment system, with additional distributed-runtime validation and production security controls identified as the next engineering priorities.
