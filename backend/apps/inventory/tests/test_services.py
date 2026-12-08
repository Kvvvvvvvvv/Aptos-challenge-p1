from datetime import timedelta
from uuid import uuid4

import pytest
from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.idempotency.models import IdempotencyRecord
from apps.inventory.models import FulfilmentNode, Inventory, InventoryMovement, SKU
from apps.inventory.services import (
    InsufficientStock,
    StockAssignment,
    adjust_stock,
    confirm_sale,
    release_stock,
    reserve_stock,
)
from apps.reservations.models import Reservation, ReservationItem


pytestmark = pytest.mark.django_db


@pytest.fixture
def inventory_row():
    node = FulfilmentNode.objects.create(code="WH-01", name="Warehouse 1", node_type="WAREHOUSE")
    sku = SKU.objects.create(sku="SKU-1", unit_price_minor=1200, currency="USD")
    return Inventory.objects.create(
        fulfilment_node=node,
        sku=sku,
        initial_qty=10,
        available_qty=10,
        safety_stock_qty=0,
    )


def make_reservation(lines):
    key = uuid4().hex
    record = IdempotencyRecord.objects.create(
        client_scope="test-client",
        key=key,
        method="POST",
        route="/api/reservations",
        request_hash="a" * 64,
        response_status=202,
        response_body={"status": "PENDING"},
        expires_at=timezone.now() + timedelta(days=1),
    )
    reservation = Reservation.objects.create(idempotency_record=record)
    items = {}
    for sku, quantity in lines:
        sku_obj, _ = SKU.objects.get_or_create(sku=sku, defaults={"currency": "USD"})
        items[sku] = ReservationItem.objects.create(
            reservation=reservation,
            sku=sku_obj,
            requested_qty=quantity,
            unit_price_minor=sku_obj.unit_price_minor,
            currency=sku_obj.currency,
        )
    return reservation, items


def assert_invariant(inventory):
    inventory.refresh_from_db()
    assert inventory.sold_qty >= 0
    assert inventory.reserved_qty >= 0
    assert inventory.available_qty >= 0
    assert inventory.sold_qty + inventory.reserved_qty + inventory.available_qty == inventory.initial_qty
    assert inventory.safety_stock_qty <= inventory.available_qty


def test_successful_reservation(inventory_row):
    reservation, _ = make_reservation([("SKU-1", 3)])

    result = reserve_stock(
        reservation.pk, [StockAssignment(inventory_row.pk, 3)], action_id=uuid4()
    )

    inventory_row.refresh_from_db()
    assert result.status == Reservation.Status.ACTIVE
    assert result.expires_at - result.held_at == timedelta(minutes=5)
    assert (inventory_row.available_qty, inventory_row.reserved_qty) == (7, 3)
    assert reservation.items.get().allocations.get().quantity == 3
    assert_invariant(inventory_row)


def test_insufficient_inventory_rejects_without_changing_stock(inventory_row):
    reservation, _ = make_reservation([("SKU-1", 11)])

    with pytest.raises(InsufficientStock):
        reserve_stock(reservation.pk, [StockAssignment(inventory_row.pk, 11)], action_id=uuid4())

    reservation.refresh_from_db()
    assert reservation.status == Reservation.Status.REJECTED
    inventory_row.refresh_from_db()
    assert (inventory_row.available_qty, inventory_row.reserved_qty) == (10, 0)
    assert inventory_row.movements.count() == 0
    assert_invariant(inventory_row)


def test_safety_stock_is_not_reservable(inventory_row):
    inventory_row.safety_stock_qty = 4
    inventory_row.save(update_fields=["safety_stock_qty"])
    reservation, _ = make_reservation([("SKU-1", 7)])

    with pytest.raises(InsufficientStock):
        reserve_stock(reservation.pk, [StockAssignment(inventory_row.pk, 7)], action_id=uuid4())

    inventory_row.refresh_from_db()
    assert inventory_row.available_qty == 10
    assert inventory_row.safety_stock_qty == 4
    assert_invariant(inventory_row)


def test_multi_sku_reservation_rolls_back_all_stock_when_one_sku_is_unavailable(inventory_row):
    second_sku = SKU.objects.create(sku="SKU-2", currency="USD")
    second_inventory = Inventory.objects.create(
        fulfilment_node=inventory_row.fulfilment_node,
        sku=second_sku,
        initial_qty=2,
        available_qty=2,
    )
    reservation, _ = make_reservation([("SKU-1", 3), ("SKU-2", 3)])

    with pytest.raises(InsufficientStock):
        reserve_stock(
            reservation.pk,
            [StockAssignment(inventory_row.pk, 3), StockAssignment(second_inventory.pk, 3)],
            action_id=uuid4(),
        )

    reservation.refresh_from_db()
    assert reservation.status == Reservation.Status.REJECTED
    inventory_row.refresh_from_db()
    second_inventory.refresh_from_db()
    assert (inventory_row.available_qty, inventory_row.reserved_qty) == (10, 0)
    assert (second_inventory.available_qty, second_inventory.reserved_qty) == (2, 0)
    assert InventoryMovement.objects.count() == 0
    assert_invariant(inventory_row)
    assert_invariant(second_inventory)


def test_reservation_release_restores_available_stock(inventory_row):
    reservation, _ = make_reservation([("SKU-1", 4)])
    reserve_stock(reservation.pk, [StockAssignment(inventory_row.pk, 4)], action_id=uuid4())

    changed = release_stock(reservation.pk, action_id=uuid4())

    inventory_row.refresh_from_db()
    reservation.refresh_from_db()
    assert changed is True
    assert reservation.status == Reservation.Status.CANCELLED
    assert (inventory_row.available_qty, inventory_row.reserved_qty) == (10, 0)
    assert_invariant(inventory_row)


def test_confirming_sale_moves_reserved_to_sold(inventory_row):
    reservation, _ = make_reservation([("SKU-1", 2)])
    reserve_stock(reservation.pk, [StockAssignment(inventory_row.pk, 2)], action_id=uuid4())

    changed = confirm_sale(reservation.pk, action_id=uuid4())

    inventory_row.refresh_from_db()
    reservation.refresh_from_db()
    assert changed is True
    assert reservation.status == Reservation.Status.CONFIRMED
    assert (inventory_row.sold_qty, inventory_row.reserved_qty, inventory_row.available_qty) == (2, 0, 8)
    assert_invariant(inventory_row)


def test_duplicate_release_does_not_create_another_movement(inventory_row):
    reservation, _ = make_reservation([("SKU-1", 2)])
    reserve_stock(reservation.pk, [StockAssignment(inventory_row.pk, 2)], action_id=uuid4())
    action_id = uuid4()

    assert release_stock(reservation.pk, action_id=action_id) is True
    movement_count = inventory_row.movements.count()
    assert release_stock(reservation.pk, action_id=action_id) is False

    inventory_row.refresh_from_db()
    assert inventory_row.movements.count() == movement_count == 2
    assert (inventory_row.available_qty, inventory_row.reserved_qty) == (10, 0)
    assert_invariant(inventory_row)


def test_adjustment_replay_is_idempotent_and_movement_key_is_unique(inventory_row):
    action_id = uuid4()
    adjust_stock(inventory_row.pk, 5, action_id=action_id)
    adjust_stock(inventory_row.pk, 5, action_id=action_id)

    inventory_row.refresh_from_db()
    assert (inventory_row.initial_qty, inventory_row.available_qty) == (15, 15)
    assert inventory_row.movements.filter(movement_type=InventoryMovement.MovementType.ADJUSTMENT).count() == 1
    assert_invariant(inventory_row)

    with pytest.raises(IntegrityError), transaction.atomic():
        InventoryMovement.objects.create(
            inventory=inventory_row,
            movement_type=InventoryMovement.MovementType.ADJUSTMENT,
            quantity=5,
            direction=InventoryMovement.Direction.IN,
            idempotency_ref=inventory_row.movements.first().idempotency_ref,
        )


def test_invariant_is_preserved_after_reserve_adjust_release_and_sale(inventory_row):
    reservation, _ = make_reservation([("SKU-1", 3)])
    reserve_stock(reservation.pk, [StockAssignment(inventory_row.pk, 3)], action_id=uuid4())
    assert_invariant(inventory_row)

    adjust_stock(inventory_row.pk, 2, action_id=uuid4())
    assert_invariant(inventory_row)

    release_stock(reservation.pk, action_id=uuid4())
    assert_invariant(inventory_row)

    sale_reservation, _ = make_reservation([("SKU-1", 2)])
    reserve_stock(sale_reservation.pk, [StockAssignment(inventory_row.pk, 2)], action_id=uuid4())
    assert_invariant(inventory_row)
    confirm_sale(sale_reservation.pk, action_id=uuid4())
    assert_invariant(inventory_row)
