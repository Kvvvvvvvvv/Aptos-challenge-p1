from datetime import timedelta
from uuid import uuid4

import pytest
from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.idempotency.models import IdempotencyRecord
from apps.inventory.models import FulfilmentNode, Inventory, InventoryMovement, SKU
from apps.inventory.services import (
    InsufficientStock,
    InventoryAdjustmentError,
    confirm_sale,
    release_stock,
    reserve_stock,
    adjust_stock,
)
from apps.reservations.models import Reservation, ReservationItem


pytestmark = pytest.mark.django_db


@pytest.fixture
def stock_context():
    node = FulfilmentNode.objects.create(code="WH-01", name="Warehouse 1", node_type="WAREHOUSE")
    sku = SKU.objects.create(sku_code="SKU-1", name="Item 1", unit_price_minor=1200, currency="USD")
    inventory = Inventory.objects.create(
        fulfilment_node=node, sku=sku, initial_qty=10, available_qty=10, safety_stock_qty=0
    )
    return node, sku, inventory


def make_reservation(lines):
    record = IdempotencyRecord.objects.create(
        client_id="test-client",
        idempotency_key=uuid4().hex,
        method="POST",
        request_path="/api/reservations/",
        request_hash="a" * 64,
        response_status=202,
        response_body={"status": "PENDING"},
        expires_at=timezone.now() + timedelta(days=1),
    )
    reservation = Reservation.objects.create(idempotency_record=record)
    for sku, quantity in lines:
        ReservationItem.objects.create(
            reservation=reservation,
            sku=sku,
            requested_quantity=quantity,
            unit_price_minor=sku.unit_price_minor,
            currency=sku.currency,
        )
    return reservation


def assert_invariant(inventory):
    inventory.refresh_from_db()
    assert inventory.sold_qty >= 0
    assert inventory.reserved_qty >= 0
    assert inventory.available_qty >= 0
    assert inventory.sold_qty + inventory.reserved_qty + inventory.available_qty == inventory.initial_qty
    assert inventory.safety_stock_qty <= inventory.available_qty


def test_successful_reservation(stock_context):
    _, sku, inventory = stock_context
    reservation = make_reservation([(sku, 3)])

    result = reserve_stock(reservation)

    inventory.refresh_from_db()
    assert result.status == Reservation.Status.ACTIVE
    assert result.expires_at - result.held_at == timedelta(minutes=5)
    assert (inventory.available_qty, inventory.reserved_qty) == (7, 3)
    assert reservation.items.get().allocations.get().allocated_quantity == 3
    assert reservation.allocation_plan.explanation["shipment_count"] == 1
    assert reservation.allocation_plan.explanation["optimality_proven"] is False
    assert reservation.allocation_plan.explanation["distance_metric"] == "unavailable"
    assert_invariant(inventory)


def test_stale_allocation_snapshot_replans_to_another_node(monkeypatch):
    from apps.inventory import services

    node_a = FulfilmentNode.objects.create(code="A-NEAR", name="A", node_type="STORE")
    node_b = FulfilmentNode.objects.create(code="B-FAR", name="B", node_type="WAREHOUSE")
    sku = SKU.objects.create(sku_code="SKU-STALE", name="Stale plan")
    row_a = Inventory.objects.create(fulfilment_node=node_a, sku=sku, initial_qty=5, available_qty=5)
    row_b = Inventory.objects.create(fulfilment_node=node_b, sku=sku, initial_qty=5, available_qty=5)
    reservation = make_reservation([(sku, 5)])
    competitor = make_reservation([(sku, 5)])
    original_commit = services._commit_allocation
    competitor_reserved = False

    def consume_planned_node(reservation_id, snapshot_data, result):
        nonlocal competitor_reserved
        if not competitor_reserved:
            competitor_reserved = True
            services.reserve_stock(competitor)
        return original_commit(reservation_id, snapshot_data, result)

    monkeypatch.setattr(services, "_commit_allocation", consume_planned_node)
    services.reserve_stock(reservation)

    allocation = reservation.items.get().allocations.get()
    assert allocation.inventory_id == row_b.pk
    row_a.refresh_from_db()
    row_b.refresh_from_db()
    assert row_a.reserved_qty == 5
    assert row_b.reserved_qty == 5
    assert reservation.allocation_plan.explanation["shipment_count"] == 1
    assert_invariant(row_a)
    assert_invariant(row_b)


def test_insufficient_inventory_rejects_without_changing_stock(stock_context):
    _, sku, inventory = stock_context
    reservation = make_reservation([(sku, 11)])

    with pytest.raises(InsufficientStock):
        reserve_stock(reservation)

    reservation.refresh_from_db()
    inventory.refresh_from_db()
    assert reservation.status == Reservation.Status.REJECTED
    assert reservation.failure_code == "INSUFFICIENT_STOCK"
    assert (inventory.available_qty, inventory.reserved_qty) == (10, 0)
    assert inventory.movements.count() == 0
    assert_invariant(inventory)


def test_safety_stock_is_not_reservable(stock_context):
    _, sku, inventory = stock_context
    inventory.safety_stock_qty = 4
    inventory.save(update_fields=["safety_stock_qty"])
    reservation = make_reservation([(sku, 7)])

    with pytest.raises(InsufficientStock):
        reserve_stock(reservation)

    inventory.refresh_from_db()
    assert inventory.available_qty == 10
    assert inventory.safety_stock_qty == 4
    assert_invariant(inventory)


def test_reservation_allocates_across_multiple_active_nodes(stock_context):
    _, sku, first = stock_context
    second_node = FulfilmentNode.objects.create(code="WH-02", name="Warehouse 2", node_type="WAREHOUSE")
    second = Inventory.objects.create(
        fulfilment_node=second_node, sku=sku, initial_qty=2, available_qty=2
    )
    first.available_qty = 2
    first.initial_qty = 2
    first.save(update_fields=["available_qty", "initial_qty"])
    reservation = make_reservation([(sku, 3)])

    reserve_stock(reservation)

    first.refresh_from_db()
    second.refresh_from_db()
    allocations = list(reservation.items.get().allocations.order_by("inventory__fulfilment_node_id"))
    assert [row.allocated_quantity for row in allocations] == [2, 1]
    assert (first.reserved_qty, second.reserved_qty) == (2, 1)
    assert_invariant(first)
    assert_invariant(second)


def test_all_skus_roll_back_when_any_sku_is_unavailable(stock_context):
    node, first_sku, first_inventory = stock_context
    second_sku = SKU.objects.create(sku_code="SKU-2", name="Item 2")
    second_inventory = Inventory.objects.create(
        fulfilment_node=node, sku=second_sku, initial_qty=2, available_qty=2
    )
    reservation = make_reservation([(first_sku, 3), (second_sku, 3)])

    with pytest.raises(InsufficientStock):
        reserve_stock(reservation)

    first_inventory.refresh_from_db()
    second_inventory.refresh_from_db()
    assert first_inventory.available_qty == 10 and first_inventory.reserved_qty == 0
    assert second_inventory.available_qty == 2 and second_inventory.reserved_qty == 0
    assert InventoryMovement.objects.count() == 0
    assert_invariant(first_inventory)
    assert_invariant(second_inventory)


def test_release_restores_available_stock(stock_context):
    _, sku, inventory = stock_context
    reservation = make_reservation([(sku, 4)])
    reserve_stock(reservation)

    assert release_stock(reservation) is True

    inventory.refresh_from_db()
    reservation.refresh_from_db()
    assert reservation.status == Reservation.Status.CANCELLED
    assert (inventory.available_qty, inventory.reserved_qty) == (10, 0)
    assert_invariant(inventory)


def test_duplicate_release_is_idempotent(stock_context):
    _, sku, inventory = stock_context
    reservation = make_reservation([(sku, 2)])
    reserve_stock(reservation)

    assert release_stock(reservation) is True
    movement_count = inventory.movements.count()
    assert release_stock(reservation) is False

    inventory.refresh_from_db()
    assert inventory.movements.count() == movement_count == 2
    assert (inventory.available_qty, inventory.reserved_qty) == (10, 0)
    assert_invariant(inventory)


def test_sale_confirmation_is_idempotent(stock_context):
    _, sku, inventory = stock_context
    reservation = make_reservation([(sku, 2)])
    reserve_stock(reservation)

    assert confirm_sale(reservation) is True
    assert confirm_sale(reservation) is False

    inventory.refresh_from_db()
    reservation.refresh_from_db()
    assert reservation.status == Reservation.Status.CONFIRMED
    assert (inventory.sold_qty, inventory.reserved_qty, inventory.available_qty) == (2, 0, 8)
    assert inventory.movements.filter(movement_type=InventoryMovement.MovementType.SALE).count() == 1
    assert_invariant(inventory)


def test_invalid_adjustment_preserves_safety_stock(stock_context):
    _, _, inventory = stock_context
    inventory.safety_stock_qty = 4
    inventory.save(update_fields=["safety_stock_qty"])

    with pytest.raises(InventoryAdjustmentError):
        adjust_stock(inventory.pk, -7, action_id=uuid4())

    inventory.refresh_from_db()
    assert (inventory.initial_qty, inventory.available_qty) == (10, 10)
    assert inventory.movements.count() == 0
    assert_invariant(inventory)


def test_duplicate_adjustment_and_movement_operation_key(stock_context):
    _, _, inventory = stock_context
    action_id = uuid4()
    adjust_stock(inventory.pk, 5, action_id=action_id)
    adjust_stock(inventory.pk, 5, action_id=action_id)

    inventory.refresh_from_db()
    movement = inventory.movements.get(movement_type=InventoryMovement.MovementType.ADJUSTMENT)
    assert (inventory.initial_qty, inventory.available_qty) == (15, 15)
    assert_invariant(inventory)
    with pytest.raises(IntegrityError), transaction.atomic():
        InventoryMovement.objects.create(
            inventory=inventory,
            movement_type=InventoryMovement.MovementType.ADJUSTMENT,
            quantity=5,
            direction=InventoryMovement.Direction.IN,
            reference_type="adjustment",
            reference_id=uuid4().hex,
            operation_key=movement.operation_key,
        )


def test_duplicate_reservation_operation_does_not_hold_twice(stock_context):
    _, sku, inventory = stock_context
    reservation = make_reservation([(sku, 3)])
    reserve_stock(reservation)
    reserve_stock(reservation)

    inventory.refresh_from_db()
    assert (inventory.available_qty, inventory.reserved_qty) == (7, 3)
    assert inventory.movements.filter(movement_type=InventoryMovement.MovementType.RESERVE).count() == 1
    assert_invariant(inventory)


def test_movement_insert_failure_rolls_back_reservation_and_stock(stock_context, monkeypatch):
    _, sku, inventory = stock_context
    reservation = make_reservation([(sku, 3)])

    def fail_create(*args, **kwargs):
        raise RuntimeError("simulated ledger write failure")

    monkeypatch.setattr(InventoryMovement.objects.__class__, "create", fail_create)
    with pytest.raises(RuntimeError, match="simulated ledger"):
        reserve_stock(reservation)

    inventory.refresh_from_db()
    reservation.refresh_from_db()
    assert reservation.status == Reservation.Status.PENDING
    assert (inventory.available_qty, inventory.reserved_qty) == (10, 0)
    assert reservation.items.get().allocations.count() == 0
    assert_invariant(inventory)


def test_movement_insert_failure_rolls_back_release(stock_context, monkeypatch):
    _, sku, inventory = stock_context
    reservation = make_reservation([(sku, 3)])
    reserve_stock(reservation)
    inventory.refresh_from_db()

    def fail_create(*args, **kwargs):
        raise RuntimeError("simulated ledger write failure")

    monkeypatch.setattr(InventoryMovement.objects.__class__, "create", fail_create)
    with pytest.raises(RuntimeError, match="simulated ledger"):
        release_stock(reservation)

    inventory.refresh_from_db()
    reservation.refresh_from_db()
    assert reservation.status == Reservation.Status.ACTIVE
    assert (inventory.available_qty, inventory.reserved_qty) == (7, 3)
    assert_invariant(inventory)


def test_invariant_after_reserve_adjust_release_and_sale(stock_context):
    _, sku, inventory = stock_context
    reservation = make_reservation([(sku, 3)])
    reserve_stock(reservation)
    assert_invariant(inventory)
    adjust_stock(inventory.pk, 2, action_id=uuid4())
    assert_invariant(inventory)
    release_stock(reservation)
    assert_invariant(inventory)

    sale_reservation = make_reservation([(sku, 2)])
    reserve_stock(sale_reservation)
    assert_invariant(inventory)
    confirm_sale(sale_reservation)
    assert_invariant(inventory)
