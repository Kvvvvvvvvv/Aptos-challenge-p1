"""Transactional operations for authoritative inventory counters."""
from collections import defaultdict
from dataclasses import dataclass
from datetime import timedelta
from uuid import NAMESPACE_URL, UUID, uuid5

from django.db import transaction
from django.db.models.functions import Now

from apps.inventory.models import Inventory, InventoryMovement
from apps.reservations.models import Reservation, ReservationItemAllocation


class InventoryOperationError(Exception):
    """Base class for rejected inventory operations."""


class InsufficientStock(InventoryOperationError):
    """A complete reservation cannot be held above node safety stock."""


class InvalidReservationState(InventoryOperationError):
    """The requested stock transition is not valid for the reservation state."""


class InvalidStockAssignment(InventoryOperationError):
    """The proposed node/SKU quantities do not match the reservation lines."""


class InventoryAdjustmentError(InventoryOperationError):
    """A stock adjustment would violate stock or safety-stock constraints."""


class IdempotencyConflict(InventoryOperationError):
    """An action identifier was reused for a different inventory operation."""


@dataclass(frozen=True)
class StockAssignment:
    """An explicit node stock row and quantity for a reservation SKU."""

    inventory_id: int
    quantity: int


def _movement_ref(action_id: UUID, inventory_id: int) -> UUID:
    """Return the same unique ledger key when an action is retried."""
    return uuid5(NAMESPACE_URL, f"aptos-inventory:{action_id}:{inventory_id}")


def _normalize_assignments(assignments: list[StockAssignment] | tuple[StockAssignment, ...]) -> dict[int, int]:
    totals: dict[int, int] = defaultdict(int)
    for assignment in assignments:
        if assignment.quantity <= 0:
            raise InvalidStockAssignment("Assignment quantities must be positive integers.")
        totals[assignment.inventory_id] += assignment.quantity
    if not totals:
        raise InvalidStockAssignment("At least one inventory assignment is required.")
    return dict(totals)


def reserve_stock(
    reservation_id: UUID,
    assignments: list[StockAssignment] | tuple[StockAssignment, ...],
    *,
    action_id: UUID,
) -> Reservation:
    """Hold every requested SKU atomically, or reject the whole reservation.

    Node selection is intentionally supplied by the caller in this phase; this
    function enforces stock correctness but does not implement allocation.
    """
    normalized = _normalize_assignments(assignments)
    try:
        return _reserve_stock_transaction(reservation_id, normalized, action_id)
    except InsufficientStock:
        # The transaction containing all row locks and stock writes has rolled
        # back. Persist the terminal outcome separately so a retry cannot hold
        # a different subset of this reservation.
        Reservation.objects.filter(
            pk=reservation_id, status=Reservation.Status.PENDING
        ).update(status=Reservation.Status.REJECTED)
        raise


@transaction.atomic
def _reserve_stock_transaction(
    reservation_id: UUID, assignment_by_inventory: dict[int, int], action_id: UUID
) -> Reservation:
    reservation = Reservation.objects.select_for_update().get(pk=reservation_id)
    refs = [_movement_ref(action_id, inventory_id) for inventory_id in assignment_by_inventory]

    if reservation.status == Reservation.Status.ACTIVE:
        persisted_allocations: dict[int, int] = defaultdict(int)
        for inventory_id, quantity in ReservationItemAllocation.objects.filter(
            reservation_item__reservation=reservation
        ).values_list("inventory_id", "quantity"):
            persisted_allocations[inventory_id] += quantity
        movements = list(
            InventoryMovement.objects.filter(idempotency_ref__in=refs).values_list(
                "idempotency_ref", "movement_type", "quantity"
            )
        )
        expected = {
            _movement_ref(action_id, inventory_id): quantity
            for inventory_id, quantity in assignment_by_inventory.items()
        }
        if dict(persisted_allocations) == assignment_by_inventory and len(movements) == len(expected) and all(
            ref in expected and movement_type == InventoryMovement.MovementType.HOLD
            and quantity == expected[ref]
            for ref, movement_type, quantity in movements
        ):
            return reservation
        if movements or persisted_allocations:
            raise IdempotencyConflict("This action id was already used for another hold.")

    if reservation.status != Reservation.Status.PENDING:
        raise InvalidReservationState(f"Cannot reserve stock for a {reservation.status} reservation.")

    items = list(reservation.items.select_for_update().order_by("sku_id", "pk"))
    requested_by_sku = {item.sku_id: item.requested_qty for item in items}
    if not requested_by_sku:
        raise InvalidStockAssignment("A reservation must contain at least one SKU line.")

    inventory_rows = list(
        Inventory.objects.filter(pk__in=assignment_by_inventory)
        .select_for_update(of=("self",))
        .order_by("fulfilment_node_id", "sku_id", "pk")
    )
    if len(inventory_rows) != len(assignment_by_inventory):
        raise InvalidStockAssignment("An inventory row in the assignment does not exist.")

    assigned_by_sku: dict[str, int] = defaultdict(int)
    for inventory in inventory_rows:
        assigned_by_sku[inventory.sku_id] += assignment_by_inventory[inventory.pk]
    if dict(assigned_by_sku) != requested_by_sku:
        raise InvalidStockAssignment("Assignments must exactly match every reservation SKU quantity.")

    items_by_sku = {item.sku_id: item for item in items}
    for inventory in inventory_rows:
        quantity = assignment_by_inventory[inventory.pk]
        if not inventory.fulfilment_node.active or not inventory.sku.active:
            raise InsufficientStock(f"{inventory.sku_id} is unavailable at the selected node.")
        if inventory.available_qty - inventory.safety_stock_qty < quantity:
            raise InsufficientStock(f"Insufficient sellable stock for {inventory.sku_id}.")

    for inventory in inventory_rows:
        quantity = assignment_by_inventory[inventory.pk]
        inventory.available_qty -= quantity
        inventory.reserved_qty += quantity
        inventory.version += 1
        inventory.save(update_fields=["available_qty", "reserved_qty", "version", "updated_at"])
        ReservationItemAllocation.objects.create(
            reservation_item=items_by_sku[inventory.sku_id],
            inventory=inventory,
            quantity=quantity,
        )
        InventoryMovement.objects.create(
            inventory=inventory,
            reservation_item=items_by_sku[inventory.sku_id],
            movement_type=InventoryMovement.MovementType.HOLD,
            quantity=quantity,
            idempotency_ref=_movement_ref(action_id, inventory.pk),
        )

    held_at = Reservation.objects.filter(pk=reservation.pk).annotate(db_now=Now()).values_list(
        "db_now", flat=True
    ).get()
    reservation.status = Reservation.Status.ACTIVE
    reservation.held_at = held_at
    reservation.expires_at = held_at + timedelta(minutes=5)
    reservation.save(update_fields=["status", "held_at", "expires_at"])
    return reservation


def release_stock(
    reservation_id: UUID,
    *,
    action_id: UUID,
    terminal_status: str = Reservation.Status.CANCELLED,
) -> bool:
    """Release every unit held by a reservation exactly once.

    Returns ``False`` when that reservation is already terminal. A caller
    choosing COMPENSATED must only do so after resolving any payment outcome.
    """
    if terminal_status not in {
        Reservation.Status.CANCELLED,
        Reservation.Status.EXPIRED,
    }:
        raise ValueError("terminal_status must be CANCELLED or EXPIRED")
    return _release_stock_transaction(reservation_id, action_id, terminal_status)


@transaction.atomic
def _release_stock_transaction(reservation_id: UUID, action_id: UUID, terminal_status: str) -> bool:
    reservation = Reservation.objects.select_for_update().get(pk=reservation_id)
    if reservation.status in {
        Reservation.Status.CANCELLED,
        Reservation.Status.EXPIRED,
        Reservation.Status.REJECTED,
    }:
        return False
    if reservation.status != Reservation.Status.ACTIVE:
        raise InvalidReservationState(f"Cannot release stock for a {reservation.status} reservation.")

    assignments = list(
        ReservationItemAllocation.objects.filter(reservation_item__reservation=reservation)
        .values_list("inventory_id", "quantity", "reservation_item_id")
    )
    inventory_ids = {inventory_id for inventory_id, _, _ in assignments}
    inventory_rows = list(
        Inventory.objects.filter(pk__in=inventory_ids)
        .select_for_update(of=("self",))
        .order_by("fulfilment_node_id", "sku_id", "pk")
    )
    rows_by_id = {inventory.pk: inventory for inventory in inventory_rows}
    if len(rows_by_id) != len(inventory_ids):
        raise InventoryOperationError("A reservation allocation references missing inventory.")

    quantities: dict[int, int] = defaultdict(int)
    for inventory_id, quantity, _ in assignments:
        quantities[inventory_id] += quantity
    item_by_id = {item.pk: item for item in reservation.items.all()}
    for inventory_id, quantity in quantities.items():
        inventory = rows_by_id[inventory_id]
        if inventory.reserved_qty < quantity:
            raise InventoryOperationError("Reserved inventory is below the reservation allocation.")
        inventory.reserved_qty -= quantity
        inventory.available_qty += quantity
        inventory.version += 1
        inventory.save(update_fields=["reserved_qty", "available_qty", "version", "updated_at"])
        item_id = next(item_id for row_id, _, item_id in assignments if row_id == inventory_id)
        InventoryMovement.objects.create(
            inventory=inventory,
            reservation_item=item_by_id[item_id],
            movement_type=InventoryMovement.MovementType.RELEASE,
            quantity=quantity,
            idempotency_ref=_movement_ref(action_id, inventory_id),
        )

    reservation.status = terminal_status
    update_fields = ["status"]
    if terminal_status == Reservation.Status.CANCELLED:
        reservation.cancelled_at = Reservation.objects.filter(pk=reservation.pk).annotate(
            db_now=Now()
        ).values_list("db_now", flat=True).get()
        update_fields.append("cancelled_at")
    elif terminal_status == Reservation.Status.EXPIRED:
        reservation.expired_at = Reservation.objects.filter(pk=reservation.pk).annotate(
            db_now=Now()
        ).values_list("db_now", flat=True).get()
        update_fields.append("expired_at")
    reservation.save(update_fields=update_fields)
    return True


def confirm_sale(reservation_id: UUID, *, action_id: UUID) -> bool:
    """Move held quantities to sold quantities exactly once."""
    return _confirm_sale_transaction(reservation_id, action_id)


@transaction.atomic
def _confirm_sale_transaction(reservation_id: UUID, action_id: UUID) -> bool:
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

    assignments = list(
        ReservationItemAllocation.objects.filter(reservation_item__reservation=reservation)
        .values_list("inventory_id", "quantity", "reservation_item_id")
    )
    inventory_ids = {inventory_id for inventory_id, _, _ in assignments}
    inventory_rows = list(
        Inventory.objects.filter(pk__in=inventory_ids)
        .select_for_update(of=("self",))
        .order_by("fulfilment_node_id", "sku_id", "pk")
    )
    rows_by_id = {inventory.pk: inventory for inventory in inventory_rows}
    quantities: dict[int, int] = defaultdict(int)
    for inventory_id, quantity, _ in assignments:
        quantities[inventory_id] += quantity
    item_by_id = {item.pk: item for item in reservation.items.all()}
    for inventory_id, quantity in quantities.items():
        inventory = rows_by_id[inventory_id]
        if inventory.reserved_qty < quantity:
            raise InventoryOperationError("Reserved inventory is below the reservation allocation.")
        inventory.reserved_qty -= quantity
        inventory.sold_qty += quantity
        inventory.version += 1
        inventory.save(update_fields=["reserved_qty", "sold_qty", "version", "updated_at"])
        item_id = next(item_id for row_id, _, item_id in assignments if row_id == inventory_id)
        InventoryMovement.objects.create(
            inventory=inventory,
            reservation_item=item_by_id[item_id],
            movement_type=InventoryMovement.MovementType.SALE,
            quantity=quantity,
            idempotency_ref=_movement_ref(action_id, inventory_id),
        )

    reservation.status = Reservation.Status.CONFIRMED
    reservation.confirmed_at = Reservation.objects.filter(pk=reservation.pk).annotate(
        db_now=Now()
    ).values_list("db_now", flat=True).get()
    reservation.save(update_fields=["status", "confirmed_at"])
    return True


def adjust_stock(inventory_id: int, delta: int, *, action_id: UUID) -> Inventory:
    """Apply a receipt/write-off to total and unreserved stock in one transaction.

    Decreases are limited to stock above the safety-stock floor. Quantities in
    reserved and sold buckets are never silently rewritten by an adjustment.
    """
    if not isinstance(delta, int) or isinstance(delta, bool) or delta == 0:
        raise InventoryAdjustmentError("delta must be a non-zero integer")
    return _adjust_stock_transaction(inventory_id, delta, action_id)


@transaction.atomic
def _adjust_stock_transaction(inventory_id: int, delta: int, action_id: UUID) -> Inventory:
    inventory = Inventory.objects.select_for_update(of=("self",)).get(pk=inventory_id)
    movement_ref = _movement_ref(action_id, inventory_id)
    existing = InventoryMovement.objects.filter(idempotency_ref=movement_ref).first()
    direction = (
        InventoryMovement.Direction.IN if delta > 0 else InventoryMovement.Direction.OUT
    )
    if existing:
        if (
            existing.inventory_id != inventory_id
            or existing.movement_type != InventoryMovement.MovementType.ADJUSTMENT
            or existing.direction != direction
            or existing.quantity != abs(delta)
        ):
            raise IdempotencyConflict("This action id was already used for a different stock adjustment.")
        return inventory

    new_available = inventory.available_qty + delta
    new_initial = inventory.initial_qty + delta
    if new_initial < 0 or new_available < inventory.safety_stock_qty:
        raise InventoryAdjustmentError("Adjustment would consume safety stock or make stock negative.")
    inventory.initial_qty = new_initial
    inventory.available_qty = new_available
    inventory.version += 1
    inventory.save(update_fields=["initial_qty", "available_qty", "version", "updated_at"])
    InventoryMovement.objects.create(
        inventory=inventory,
        movement_type=InventoryMovement.MovementType.ADJUSTMENT,
        quantity=abs(delta),
        direction=direction,
        idempotency_ref=movement_ref,
    )
    return inventory
