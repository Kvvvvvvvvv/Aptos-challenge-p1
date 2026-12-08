from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from uuid import uuid4

import pytest
from django.db import close_old_connections, connection, connections
from django.utils import timezone

from apps.idempotency.models import IdempotencyRecord
from apps.inventory.models import FulfilmentNode, Inventory, SKU
from apps.inventory.services import InsufficientStock, reserve_stock
from apps.reservations.models import Reservation, ReservationItem


pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.skipif(connection.vendor != "postgresql", reason="PostgreSQL row locks are required"),
]


def _make_reservation(sku, client_id):
    record = IdempotencyRecord.objects.create(
        client_id=client_id,
        idempotency_key=uuid4().hex,
        method="POST",
        request_path="/api/reservations/",
        request_hash=(uuid4().hex * 2),
        response_status=202,
        response_body={"status": "PENDING"},
        expires_at=timezone.now() + timedelta(days=1),
    )
    reservation = Reservation.objects.create(idempotency_record=record)
    ReservationItem.objects.create(
        reservation=reservation,
        sku=sku,
        requested_quantity=1,
        unit_price_minor=sku.unit_price_minor,
        currency=sku.currency,
    )
    return reservation.pk


def _reserve_at_barrier(barrier, reservation_id):
    close_old_connections()
    try:
        barrier.wait(timeout=10)
        reserve_stock(reservation_id)
        return "reserved"
    except InsufficientStock:
        return "insufficient"
    finally:
        connections.close_all()


def test_two_connections_racing_for_last_unit_only_allow_one_reservation():
    node = FulfilmentNode.objects.create(code="RACE-01", name="Race node", node_type="WAREHOUSE")
    sku = SKU.objects.create(sku_code="RACE-SKU", name="Race item")
    inventory = Inventory.objects.create(
        fulfilment_node=node, sku=sku, initial_qty=1, available_qty=1
    )
    reservation_ids = [
        _make_reservation(sku, "race-client-a"),
        _make_reservation(sku, "race-client-b"),
    ]

    # The barrier only synchronizes test starts; database row locks serialize the service operations.
    barrier = Barrier(3)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(_reserve_at_barrier, barrier, rid) for rid in reservation_ids]
        barrier.wait(timeout=10)
        outcomes = [future.result(timeout=20) for future in futures]

    inventory.refresh_from_db()
    assert sorted(outcomes) == ["insufficient", "reserved"]
    assert (inventory.sold_qty, inventory.reserved_qty, inventory.available_qty) == (0, 1, 0)
    assert inventory.sold_qty + inventory.reserved_qty + inventory.available_qty == inventory.initial_qty
    assert inventory.movements.count() == 1


def test_concurrent_requests_for_multiple_skus_preserve_stock_invariant():
    node_a = FulfilmentNode.objects.create(code="RACE-A", name="Race node A", node_type="WAREHOUSE")
    node_b = FulfilmentNode.objects.create(code="RACE-B", name="Race node B", node_type="STORE")
    skus = [SKU.objects.create(sku_code=f"RACE-MULTI-{i}", name=f"Item {i}") for i in range(2)]
    inventories = []
    for sku in skus:
        inventories.extend([
            Inventory.objects.create(fulfilment_node=node_a, sku=sku, initial_qty=1, available_qty=1),
            Inventory.objects.create(fulfilment_node=node_b, sku=sku, initial_qty=1, available_qty=1),
        ])

    reservation_ids = []
    for client in ("multi-a", "multi-b"):
        record = IdempotencyRecord.objects.create(
            client_id=client,
            idempotency_key=uuid4().hex,
            method="POST",
            request_path="/api/reservations/",
            request_hash=uuid4().hex * 2,
            response_status=202,
            response_body={"status": "PENDING"},
            expires_at=timezone.now() + timedelta(days=1),
        )
        reservation = Reservation.objects.create(idempotency_record=record)
        # Insert in opposite orders to exercise deterministic item/inventory lock ordering.
        ordered_skus = skus if client == "multi-a" else list(reversed(skus))
        ReservationItem.objects.bulk_create([
            ReservationItem(reservation=reservation, sku=sku, requested_quantity=1,
                            unit_price_minor=sku.unit_price_minor, currency=sku.currency)
            for sku in ordered_skus
        ])
        reservation_ids.append(reservation.pk)

    barrier = Barrier(3)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(_reserve_at_barrier, barrier, rid) for rid in reservation_ids]
        barrier.wait(timeout=10)
        outcomes = [future.result(timeout=30) for future in futures]

    assert outcomes == ["reserved", "reserved"]
    for inventory in inventories:
        inventory.refresh_from_db()
        assert inventory.sold_qty + inventory.reserved_qty + inventory.available_qty == inventory.initial_qty
        assert inventory.sold_qty >= 0 and inventory.reserved_qty >= 0 and inventory.available_qty >= 0
        assert inventory.available_qty >= inventory.safety_stock_qty
