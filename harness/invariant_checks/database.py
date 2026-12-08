"""Read-only PostgreSQL-backed inventory and reservation invariant checks."""
from collections import defaultdict
from django.db.models import Count

from apps.checkout.models import CheckoutSaga
from apps.inventory.models import Inventory, InventoryMovement
from apps.orders.models import CustomerOrder
from apps.payments.models import MockProviderTransaction, Payment
from apps.reservations.models import Reservation, ReservationItemAllocation


LIVE_RESERVATION_STATES = (Reservation.Status.ACTIVE, Reservation.Status.CHECKOUT_PENDING)


def check_database_invariants():
    violations = []
    for row in Inventory.objects.select_related("fulfilment_node", "sku").iterator(chunk_size=2000):
        problems = []
        if row.sold_qty + row.reserved_qty + row.available_qty != row.initial_qty:
            problems.append("quantity_balance")
        if min(row.sold_qty, row.reserved_qty, row.available_qty, row.safety_stock_qty) < 0:
            problems.append("negative_quantity")
        if row.safety_stock_qty > row.available_qty:
            problems.append("safety_stock_exceeds_available")
        if problems:
            violations.append({"type": "inventory", "inventory_id": row.pk,
                               "node": row.fulfilment_node.code, "sku": row.sku.sku_code,
                               "violations": problems})

    duplicate_pairs = Inventory.objects.values("fulfilment_node_id", "sku_id").annotate(
        row_count=Count("id")
    ).filter(row_count__gt=1)
    for pair in duplicate_pairs:
        violations.append({"type": "duplicate_node_sku", **pair})

    active_item_ids = list(ReservationItemAllocation.objects.filter(
        reservation_item__reservation__status__in=LIVE_RESERVATION_STATES
    ).values_list("reservation_item_id", flat=True).distinct())
    allocated_quantity = defaultdict(int)
    for item_id, quantity in ReservationItemAllocation.objects.filter(
        reservation_item_id__in=active_item_ids
    ).values_list("reservation_item_id", "allocated_quantity"):
        allocated_quantity[item_id] += quantity
    for item_id, requested in Reservation.objects.filter(
        status__in=LIVE_RESERVATION_STATES, items__isnull=False
    ).values_list("items__id", "items__requested_quantity"):
        if allocated_quantity[item_id] != requested:
            violations.append({"type": "live_reservation_allocation_mismatch",
                               "reservation_item_id": item_id, "requested": requested,
                               "allocated": allocated_quantity[item_id]})
    # Reserved stock must be explained by live reservation allocations. Closed
    # reservations retain historical allocation rows, but they are excluded.
    expected_by_inventory = defaultdict(int)
    for inventory_id, quantity in ReservationItemAllocation.objects.filter(
        reservation_item__reservation__status__in=LIVE_RESERVATION_STATES
    ).values_list("inventory_id", "allocated_quantity"):
        expected_by_inventory[inventory_id] += quantity
    for inventory_id, reserved in Inventory.objects.values_list("id", "reserved_qty"):
        if expected_by_inventory[inventory_id] != reserved:
            violations.append({"type": "reserved_counter_allocation_mismatch",
                               "inventory_id": inventory_id, "reserved": reserved,
                               "live_allocated": expected_by_inventory[inventory_id]})

    # Unique operation_key is the database arbiter; this query also reports if
    # the constraint was ever weakened in a test schema or imported database.
    for row in InventoryMovement.objects.values("operation_key").annotate(
        row_count=Count("id")
    ).filter(row_count__gt=1):
        violations.append({"type": "duplicate_inventory_movement", **row})
    for row in InventoryMovement.objects.filter(
        reference_type="reservation",
        movement_type__in=[InventoryMovement.MovementType.RESERVE,
                           InventoryMovement.MovementType.RELEASE,
                           InventoryMovement.MovementType.SALE],
    ).values("inventory_id", "reference_id", "movement_type").annotate(
        row_count=Count("id")
    ).filter(row_count__gt=1):
        violations.append({"type": "duplicate_reservation_stock_effect", **row})

    for saga in CheckoutSaga.objects.filter(state=CheckoutSaga.State.COMPLETED).filter(order__isnull=True):
        violations.append({"type": "completed_saga_without_order", "saga_id": str(saga.pk)})
    for order in CustomerOrder.objects.exclude(saga__state=CheckoutSaga.State.COMPLETED).values_list("id", "saga_id"):
        violations.append({"type": "order_without_completed_saga", "order_id": str(order[0]),
                           "saga_id": str(order[1])})
    for order in CustomerOrder.objects.exclude(saga__payment__status=Payment.Status.SUCCEEDED).values_list("id", flat=True):
        violations.append({"type": "order_without_successful_payment", "order_id": str(order)})
    for row in MockProviderTransaction.objects.values("provider_idempotency_key").annotate(
        row_count=Count("id")
    ).filter(row_count__gt=1):
        violations.append({"type": "duplicate_provider_payment", **row})
    return {"status": "PASS" if not violations else "FAIL",
            "inventory_rows_checked": Inventory.objects.count(),
            "reservations_checked": Reservation.objects.count(),
            "movement_rows_checked": InventoryMovement.objects.count(),
            "sagas_checked": CheckoutSaga.objects.count(),
            "orders_checked": CustomerOrder.objects.count(),
            "payments_checked": Payment.objects.count(),
            "provider_transactions_checked": MockProviderTransaction.objects.count(),
            "violation_count": len(violations), "violations": violations}
