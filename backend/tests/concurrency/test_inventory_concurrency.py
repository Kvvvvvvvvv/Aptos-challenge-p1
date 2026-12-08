from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from uuid import uuid4

import pytest
from django.db import close_old_connections, connection, connections
from django.utils import timezone
from rest_framework.test import APIClient

from apps.idempotency.models import IdempotencyRecord
from apps.inventory.models import FulfilmentNode, Inventory, SKU
from apps.inventory.services import InsufficientStock, reserve_stock
from apps.reservations.models import Reservation, ReservationItem
from apps.reservations.tasks import expire_due_reservations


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


def _post_reservation_at_barrier(barrier, base_url, client_id, sku_code, key):
    close_old_connections()
    try:
        barrier.wait(timeout=10)
        response = APIClient().post(
            base_url,
            {"customer_id": client_id, "items": [{"sku_code": sku_code, "quantity": 1}]},
            format="json",
            HTTP_IDEMPOTENCY_KEY=key,
            HTTP_X_CLIENT_ID=client_id,
        )
        return response.status_code, response.data
    finally:
        connections.close_all()


def test_concurrent_duplicate_create_requests_make_one_reservation():
    node = FulfilmentNode.objects.create(code="IDEM-RACE", name="Idempotency race", node_type="WAREHOUSE")
    sku = SKU.objects.create(sku_code="IDEM-RACE-SKU", name="Idempotency item")
    Inventory.objects.create(fulfilment_node=node, sku=sku, initial_qty=5, available_qty=5)

    barrier = Barrier(3)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(
                _post_reservation_at_barrier,
                barrier,
                "/api/reservations/",
                "same-client",
                sku.sku_code,
                "duplicate-create-race",
            )
            for _ in range(2)
        ]
        barrier.wait(timeout=10)
        responses = [future.result(timeout=30) for future in futures]

    assert [code for code, _ in responses] == [202, 202]
    assert responses[0][1] == responses[1][1]
    assert Reservation.objects.count() == 1
    assert IdempotencyRecord.objects.filter(idempotency_key="duplicate-create-race").count() == 1


def _cancel_at_barrier(barrier, reservation_id, key):
    close_old_connections()
    try:
        barrier.wait(timeout=10)
        response = APIClient().post(
            f"/api/reservations/{reservation_id}/cancel/",
            {},
            format="json",
            HTTP_IDEMPOTENCY_KEY=key,
        )
        return response.status_code, response.data
    finally:
        connections.close_all()


def test_concurrent_duplicate_cancellations_release_once():
    node = FulfilmentNode.objects.create(code="CANCEL-RACE", name="Cancel race", node_type="WAREHOUSE")
    sku = SKU.objects.create(sku_code="CANCEL-RACE-SKU", name="Cancel item")
    inventory = Inventory.objects.create(fulfilment_node=node, sku=sku, initial_qty=1, available_qty=1)
    reservation_id = _make_reservation(sku, "cancel-race-client")
    reserve_stock(reservation_id)

    barrier = Barrier(3)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(_cancel_at_barrier, barrier, reservation_id, "same-cancel-key")
            for _ in range(2)
        ]
        barrier.wait(timeout=10)
        responses = [future.result(timeout=30) for future in futures]

    assert [code for code, _ in responses] == [200, 200]
    assert responses[0][1] == responses[1][1]
    inventory.refresh_from_db()
    assert (inventory.available_qty, inventory.reserved_qty) == (1, 0)
    assert inventory.movements.filter(movement_type="RELEASE").count() == 1


def _expire_at_barrier(barrier):
    close_old_connections()
    try:
        barrier.wait(timeout=10)
        return expire_due_reservations()
    finally:
        connections.close_all()


def test_two_expiry_workers_do_not_release_the_same_reservation():
    node = FulfilmentNode.objects.create(code="EXP-RACE", name="Expiry race", node_type="WAREHOUSE")
    sku = SKU.objects.create(sku_code="EXP-RACE-SKU", name="Expiry item")
    inventory = Inventory.objects.create(fulfilment_node=node, sku=sku, initial_qty=1, available_qty=1)
    reservation_id = _make_reservation(sku, "expiry-race-client")
    reserve_stock(reservation_id)
    Reservation.objects.filter(pk=reservation_id).update(expires_at=timezone.now() - timedelta(seconds=1))

    barrier = Barrier(3)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(_expire_at_barrier, barrier) for _ in range(2)]
        barrier.wait(timeout=10)
        counts = [future.result(timeout=30) for future in futures]

    inventory.refresh_from_db()
    reservation = Reservation.objects.get(pk=reservation_id)
    assert sum(counts) == 1
    assert reservation.status == Reservation.Status.EXPIRED
    assert (inventory.available_qty, inventory.reserved_qty) == (1, 0)
    assert inventory.movements.filter(movement_type="RELEASE").count() == 1
