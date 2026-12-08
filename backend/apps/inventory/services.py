"""Transactional inventory operations; PostgreSQL row locks protect stock."""
from collections import defaultdict
from datetime import timedelta
from uuid import NAMESPACE_URL, UUID, uuid5

from django.db import transaction
from django.db.models.functions import Now
from math import asin, cos, radians, sin, sqrt
from django.conf import settings

from apps.audit.models import ReservationAuditEvent
from apps.audit.services import record_reservation_event
from apps.idempotency.models import IdempotencyRecord
from apps.inventory.models import Inventory, InventoryMovement
from apps.reservations.models import Reservation, ReservationItemAllocation
from apps.allocation.engine import AllocationCandidate, AllocationProblem, optimize_allocation
from apps.allocation.models import AllocationPlan


class InventoryOperationError(Exception):
    """Base class for rejected inventory operations."""


class InsufficientStock(InventoryOperationError):
    """A complete reservation cannot be fulfilled above safety stock."""


class InvalidReservationState(InventoryOperationError):
    """The requested stock transition is invalid for the reservation state."""


class InventoryAdjustmentError(InventoryOperationError):
    """An adjustment would violate stock or safety-stock constraints."""


class IdempotencyConflict(InventoryOperationError):
    """An operation key was reused for a different inventory effect."""


def _operation_key(operation: str, reference_id: str, inventory_id: int) -> UUID:
    return uuid5(NAMESPACE_URL, f"aptos-inventory:{operation}:{reference_id}:{inventory_id}")


def _reservation_pk(reservation: Reservation | UUID) -> UUID:
    return reservation.pk if isinstance(reservation, Reservation) else reservation


def reserve_stock(
    reservation: Reservation | UUID,
    *,
    preferred_node_ids: list[int] | None = None,
) -> Reservation:
    """Plan from a snapshot, then lock selected rows and revalidate before commit."""
    reservation_id = _reservation_pk(reservation)
    try:
        for _ in range(settings.ALLOCATION_COMMIT_RETRIES + 1):
            snapshot = _allocation_snapshot(reservation_id, preferred_node_ids)
            if snapshot[0] is None:
                return _existing_active_reservation(snapshot[1])
            result = optimize_allocation(
                snapshot[0], max_states=settings.ALLOCATION_MAX_STATES,
                max_seconds=settings.ALLOCATION_MAX_SECONDS,
            )
            if not result.feasible:
                raise InsufficientStock("Insufficient sellable stock for the complete reservation.")
            try:
                return _commit_allocation(reservation_id, snapshot[1], result)
            except StaleAllocationPlan:
                continue
        raise InsufficientStock("Inventory changed while allocation was being committed.")
    except InsufficientStock:
        # The stock transaction has rolled back in full. Persist the operation
        # result separately so another delivery cannot partially retry it.
        with transaction.atomic():
            record_id = Reservation.objects.filter(pk=reservation_id).values_list(
                "idempotency_record_id", flat=True
            ).first()
            rejected = Reservation.objects.filter(
                pk=reservation_id, status=Reservation.Status.PENDING
            ).update(
                status=Reservation.Status.REJECTED,
                failure_code="INSUFFICIENT_STOCK",
                updated_at=Now(),
            )
            if record_id:
                IdempotencyRecord.objects.filter(pk=record_id).update(
                    state=IdempotencyRecord.State.FAILED_FINAL,
                    lease_until=None,
                    updated_at=Now(),
                )
            if rejected:
                rejected_reservation = Reservation.objects.get(pk=reservation_id)
                record_reservation_event(
                    rejected_reservation,
                    ReservationAuditEvent.EventType.REJECTED,
                    reservation_id,
                    metadata={"failure_code": "INSUFFICIENT_STOCK"},
                )
        raise


class StaleAllocationPlan(Exception):
    """The snapshot no longer fits current locked inventory."""


def _existing_active_reservation(reservation):
    allocations = list(ReservationItemAllocation.objects.filter(
        reservation_item__reservation=reservation
    ).values_list("inventory_id", "allocated_quantity"))
    movements = {m.operation_key: (m.movement_type, m.quantity) for m in InventoryMovement.objects.filter(
        reference_type="reservation", reference_id=str(reservation.pk)
    )}
    if allocations and all(movements.get(_operation_key("reserve", str(reservation.pk), inventory_id)) ==
                           (InventoryMovement.MovementType.RESERVE, quantity)
                           for inventory_id, quantity in allocations):
        return reservation
    raise IdempotencyConflict("The reservation is active with a different or incomplete stock operation.")


def _haversine_km(lat1, lon1, lat2, lon2):
    radius = 6371.0088
    dlat, dlon = radians(float(lat2 - lat1)), radians(float(lon2 - lon1))
    value = sin(dlat / 2) ** 2 + cos(radians(float(lat1))) * cos(radians(float(lat2))) * sin(dlon / 2) ** 2
    return 2 * radius * asin(sqrt(value))


def _allocation_snapshot(reservation_id, preferred_node_ids):
    reservation = Reservation.objects.get(pk=reservation_id)
    items = list(reservation.items.select_related("sku").order_by("sku__sku_code", "pk"))
    if not items:
        raise InvalidReservationState("A reservation must contain at least one item.")
    if reservation.status == Reservation.Status.ACTIVE:
        return None, reservation
    if reservation.status != Reservation.Status.PENDING:
        raise InvalidReservationState(f"Cannot reserve stock for a {reservation.status} reservation.")
    requested = {}
    for item in items:
        if not item.sku.is_active:
            raise InsufficientStock(f"SKU {item.sku.sku_code} is inactive.")
        requested[item.sku.sku_code] = item.requested_quantity
    inventory_query = Inventory.objects.filter(
        sku_id__in=requested,
        fulfilment_node__is_active=True,
        sku__is_active=True,
    )
    if preferred_node_ids:
        inventory_query = inventory_query.filter(fulfilment_node_id__in=preferred_node_ids)
    rows = list(inventory_query.select_related("fulfilment_node", "sku").order_by("fulfilment_node__code", "sku_id", "pk"))
    nodes = {}
    row_by_key = {}
    for row in rows:
        node = row.fulfilment_node
        nodes[node.pk] = node
        row_by_key[(node.pk, row.sku.sku_code)] = row
    distance_available = bool(
        reservation.customer_latitude is not None
        and reservation.customer_longitude is not None
        and nodes
        and all(n.latitude is not None and n.longitude is not None for n in nodes.values())
    )
    candidates = []
    for node in sorted(nodes.values(), key=lambda n: (n.code, n.pk)):
        capacities = {
            sku: max(0, row_by_key[(node.pk, sku)].available_qty - row_by_key[(node.pk, sku)].safety_stock_qty)
            for sku in requested if (node.pk, sku) in row_by_key
        }
        distance = _haversine_km(reservation.customer_latitude, reservation.customer_longitude, node.latitude, node.longitude) if distance_available else None
        candidates.append(AllocationCandidate(node.pk, node.code, capacities, distance))
    problem = AllocationProblem(requested, tuple(candidates), distance_available)
    return problem, (items, row_by_key)


@transaction.atomic
def _commit_allocation(reservation_id, snapshot_data, result):
    reservation = Reservation.objects.select_for_update().get(pk=reservation_id)
    if reservation.status == Reservation.Status.ACTIVE:
        return _existing_active_reservation(reservation)
    if reservation.status != Reservation.Status.PENDING:
        raise InvalidReservationState(f"Cannot reserve stock for a {reservation.status} reservation.")
    items, row_by_key = snapshot_data
    item_by_sku = {item.sku.sku_code: item for item in items}
    wanted_keys = {(line.node_id, line.sku_code) for line in result.allocations}
    ids = [row_by_key[key].pk for key in wanted_keys]
    locked = list(Inventory.objects.filter(pk__in=ids).select_for_update(of=("self",)).select_related("sku", "fulfilment_node").order_by("fulfilment_node_id", "sku_id", "pk"))
    locked_by_key = {(row.fulfilment_node_id, row.sku.sku_code): row for row in locked}
    for line in result.allocations:
        row = locked_by_key.get((line.node_id, line.sku_code))
        if row is None or not row.fulfilment_node.is_active or not row.sku.is_active or row.available_qty - row.safety_stock_qty < line.quantity:
            raise StaleAllocationPlan
    if InventoryMovement.objects.filter(reference_type="reservation", reference_id=str(reservation.pk), movement_type=InventoryMovement.MovementType.RESERVE).exists():
        raise IdempotencyConflict("A reservation stock movement already exists without a matching active state.")
    plan = [(item_by_sku[line.sku_code], locked_by_key[(line.node_id, line.sku_code)], line.quantity) for line in result.allocations]
    for item, row, quantity in plan:
        row.available_qty -= quantity
        row.reserved_qty += quantity
        row.version += 1
        row.save(update_fields=["available_qty", "reserved_qty", "version", "updated_at"])
        ReservationItemAllocation.objects.create(
            reservation_item=item,
            inventory=row,
            allocated_quantity=quantity,
        )
        InventoryMovement.objects.create(
            inventory=row,
            reservation_item=item,
            movement_type=InventoryMovement.MovementType.RESERVE,
            quantity=quantity,
            reference_type="reservation",
            reference_id=str(reservation.pk),
            operation_key=_operation_key("reserve", str(reservation.pk), row.pk),
        )

    held_at = Reservation.objects.filter(pk=reservation.pk).annotate(db_now=Now()).values_list(
        "db_now", flat=True
    ).get()
    reservation.status = Reservation.Status.ACTIVE
    reservation.held_at = held_at
    reservation.expires_at = held_at + timedelta(minutes=5)
    reservation.failure_code = None
    reservation.save(update_fields=["status", "held_at", "expires_at", "failure_code", "updated_at"])
    AllocationPlan.objects.update_or_create(
        reservation=reservation,
        defaults={
            "algorithm_used": result.algorithm_used,
            "optimality_proven": result.optimality_proven,
            "shipment_count_optimality_proven": result.shipment_count_optimality_proven,
            "explored_states": result.explored_states,
            "termination_reason": result.termination_reason,
            "fallback_to_greedy": result.fallback_to_greedy,
            "elapsed_ms": result.elapsed_ms,
            "distance_metric": result.distance_metric,
            "total_distance_km": result.total_distance_km,
            "explanation": result.as_dict(),
        },
    )
    IdempotencyRecord.objects.filter(pk=reservation.idempotency_record_id).update(
        state=IdempotencyRecord.State.COMPLETED,
        lease_until=None,
        updated_at=Now(),
    )
    record_reservation_event(
        reservation,
        ReservationAuditEvent.EventType.ACTIVATED,
        reservation.pk,
        metadata={"item_count": len(items)},
    )
    return reservation


def release_stock(
    reservation: Reservation | UUID,
    *,
    terminal_status: str = Reservation.Status.CANCELLED,
    audit_operation_ref: UUID | None = None,
) -> bool:
    """Release an active reservation exactly once; return False on a duplicate."""
    if terminal_status not in {
        Reservation.Status.CANCELLED,
        Reservation.Status.EXPIRED,
        Reservation.Status.COMPENSATED,
    }:
        raise ValueError("terminal_status must be CANCELLED, EXPIRED, or COMPENSATED")
    return _release_stock_transaction(
        _reservation_pk(reservation), terminal_status, audit_operation_ref
    )


@transaction.atomic
def _release_stock_transaction(
    reservation_id: UUID,
    terminal_status: str,
    audit_operation_ref: UUID | None,
) -> bool:
    reservation = Reservation.objects.select_for_update().get(pk=reservation_id)
    if reservation.status in {
        Reservation.Status.CANCELLED,
        Reservation.Status.EXPIRED,
        Reservation.Status.COMPENSATED,
        Reservation.Status.REJECTED,
    }:
        return False
    required_current_status = (
        Reservation.Status.CHECKOUT_PENDING
        if terminal_status == Reservation.Status.COMPENSATED
        else Reservation.Status.ACTIVE
    )
    if reservation.status != required_current_status:
        raise InvalidReservationState(f"Cannot release stock for a {reservation.status} reservation.")
    if terminal_status == Reservation.Status.EXPIRED:
        db_now = Reservation.objects.filter(pk=reservation.pk).annotate(db_now=Now()).values_list(
            "db_now", flat=True
        ).get()
        if reservation.expires_at is None or reservation.expires_at > db_now:
            raise InvalidReservationState("The active reservation has not expired yet.")

    allocations = list(
        ReservationItemAllocation.objects.filter(reservation_item__reservation=reservation)
        .values_list("inventory_id", "allocated_quantity", "reservation_item_id")
    )
    if not allocations:
        raise InventoryOperationError("An active reservation has no stock allocations.")
    inventory_ids = {inventory_id for inventory_id, _, _ in allocations}
    locked_inventory = list(
        Inventory.objects.filter(pk__in=inventory_ids)
        .select_for_update(of=("self",))
        .order_by("fulfilment_node_id", "sku_id", "pk")
    )
    rows_by_id = {row.pk: row for row in locked_inventory}
    if len(rows_by_id) != len(inventory_ids):
        raise InventoryOperationError("A reservation allocation references missing inventory.")

    quantities: dict[int, int] = defaultdict(int)
    item_by_inventory: dict[int, int] = {}
    for inventory_id, quantity, item_id in allocations:
        quantities[inventory_id] += quantity
        item_by_inventory[inventory_id] = item_id
    items_by_id = {item.pk: item for item in reservation.items.all()}
    for inventory_id, quantity in quantities.items():
        row = rows_by_id[inventory_id]
        if row.reserved_qty < quantity:
            raise InventoryOperationError("Reserved inventory is below the allocation quantity.")
        row.reserved_qty -= quantity
        row.available_qty += quantity
        row.version += 1
        row.save(update_fields=["reserved_qty", "available_qty", "version", "updated_at"])
        InventoryMovement.objects.create(
            inventory=row,
            reservation_item=items_by_id[item_by_inventory[inventory_id]],
            movement_type=InventoryMovement.MovementType.RELEASE,
            quantity=quantity,
            reference_type="reservation",
            reference_id=str(reservation.pk),
            operation_key=_operation_key(
                "compensate" if terminal_status == Reservation.Status.COMPENSATED else "release",
                str(reservation.pk),
                inventory_id,
            ),
        )

    reservation.status = terminal_status
    now = Reservation.objects.filter(pk=reservation.pk).annotate(db_now=Now()).values_list(
        "db_now", flat=True
    ).get()
    update_fields = ["status", "updated_at"]
    if terminal_status == Reservation.Status.CANCELLED:
        reservation.cancelled_at = now
        update_fields.append("cancelled_at")
    elif terminal_status == Reservation.Status.EXPIRED:
        reservation.expired_at = now
        update_fields.append("expired_at")
    else:
        reservation.compensated_at = now
        update_fields.append("compensated_at")
    reservation.save(update_fields=update_fields)
    event_type = {
        Reservation.Status.CANCELLED: ReservationAuditEvent.EventType.CANCELLED,
        Reservation.Status.EXPIRED: ReservationAuditEvent.EventType.EXPIRED,
        Reservation.Status.COMPENSATED: ReservationAuditEvent.EventType.COMPENSATED,
    }[terminal_status]
    record_reservation_event(
        reservation,
        event_type,
        audit_operation_ref or reservation.pk,
        metadata={"released_inventory_rows": len(quantities)},
    )
    return True


def confirm_sale(reservation: Reservation | UUID) -> bool:
    """Move reservation quantities to sold, preserving total stock."""
    return _confirm_sale_transaction(_reservation_pk(reservation))


@transaction.atomic
def _confirm_sale_transaction(reservation_id: UUID) -> bool:
    reservation = Reservation.objects.select_for_update().get(pk=reservation_id)
    if reservation.status == Reservation.Status.CONFIRMED:
        return False
    if reservation.status not in {Reservation.Status.ACTIVE, Reservation.Status.CHECKOUT_PENDING}:
        raise InvalidReservationState(f"Cannot confirm a sale for a {reservation.status} reservation.")
    if reservation.status == Reservation.Status.ACTIVE:
        db_now = Reservation.objects.filter(pk=reservation.pk).annotate(db_now=Now()).values_list(
            "db_now", flat=True
        ).get()
        if reservation.expires_at is None or reservation.expires_at <= db_now:
            raise InvalidReservationState("Cannot confirm an expired cart reservation.")

    allocations = list(
        ReservationItemAllocation.objects.filter(reservation_item__reservation=reservation)
        .values_list("inventory_id", "allocated_quantity", "reservation_item_id")
    )
    if not allocations:
        raise InventoryOperationError("An active reservation has no stock allocations.")
    inventory_ids = {inventory_id for inventory_id, _, _ in allocations}
    locked_inventory = list(
        Inventory.objects.filter(pk__in=inventory_ids)
        .select_for_update(of=("self",))
        .order_by("fulfilment_node_id", "sku_id", "pk")
    )
    rows_by_id = {row.pk: row for row in locked_inventory}
    if len(rows_by_id) != len(inventory_ids):
        raise InventoryOperationError("A reservation allocation references missing inventory.")
    quantities: dict[int, int] = defaultdict(int)
    item_by_inventory: dict[int, int] = {}
    for inventory_id, quantity, item_id in allocations:
        quantities[inventory_id] += quantity
        item_by_inventory[inventory_id] = item_id
    items_by_id = {item.pk: item for item in reservation.items.all()}
    for inventory_id, quantity in quantities.items():
        row = rows_by_id[inventory_id]
        if row.reserved_qty < quantity:
            raise InventoryOperationError("Reserved inventory is below the allocation quantity.")
        row.reserved_qty -= quantity
        row.sold_qty += quantity
        row.version += 1
        row.save(update_fields=["reserved_qty", "sold_qty", "version", "updated_at"])
        InventoryMovement.objects.create(
            inventory=row,
            reservation_item=items_by_id[item_by_inventory[inventory_id]],
            movement_type=InventoryMovement.MovementType.SALE,
            quantity=quantity,
            reference_type="reservation",
            reference_id=str(reservation.pk),
            operation_key=_operation_key("sale", str(reservation.pk), inventory_id),
        )
    reservation.status = Reservation.Status.CONFIRMED
    reservation.confirmed_at = Reservation.objects.filter(pk=reservation.pk).annotate(
        db_now=Now()
    ).values_list("db_now", flat=True).get()
    reservation.save(update_fields=["status", "confirmed_at", "updated_at"])
    record_reservation_event(
        reservation,
        ReservationAuditEvent.EventType.CONFIRMED,
        reservation.pk,
    )
    return True


def adjust_stock(inventory_id: int, delta: int, *, action_id: UUID) -> Inventory:
    """Apply a receipt/write-off only to unreserved stock above safety stock."""
    if not isinstance(delta, int) or isinstance(delta, bool) or delta == 0:
        raise InventoryAdjustmentError("delta must be a non-zero integer")
    return _adjust_stock_transaction(inventory_id, delta, action_id)


@transaction.atomic
def _adjust_stock_transaction(inventory_id: int, delta: int, action_id: UUID) -> Inventory:
    row = Inventory.objects.select_for_update(of=("self",)).get(pk=inventory_id)
    operation_key = _operation_key("adjustment", str(action_id), inventory_id)
    direction = InventoryMovement.Direction.IN if delta > 0 else InventoryMovement.Direction.OUT
    existing = InventoryMovement.objects.filter(operation_key=operation_key).first()
    if existing:
        if (
            existing.movement_type != InventoryMovement.MovementType.ADJUSTMENT
            or existing.direction != direction
            or existing.quantity != abs(delta)
        ):
            raise IdempotencyConflict("This action id was already used for a different adjustment.")
        return row

    available = row.available_qty + delta
    initial = row.initial_qty + delta
    if initial < 0 or available < row.safety_stock_qty:
        raise InventoryAdjustmentError("Adjustment would consume safety stock or make stock negative.")
    row.initial_qty = initial
    row.available_qty = available
    row.version += 1
    row.save(update_fields=["initial_qty", "available_qty", "version", "updated_at"])
    InventoryMovement.objects.create(
        inventory=row,
        movement_type=InventoryMovement.MovementType.ADJUSTMENT,
        quantity=abs(delta),
        direction=direction,
        reference_type="adjustment",
        reference_id=str(action_id),
        operation_key=operation_key,
    )
    return row
