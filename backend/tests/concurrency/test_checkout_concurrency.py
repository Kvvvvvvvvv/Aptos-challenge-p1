from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from uuid import uuid4

import pytest
from django.db import close_old_connections, connection, connections
from django.utils import timezone
from rest_framework.test import APIClient

from apps.checkout.models import CheckoutSaga
from apps.checkout.services import claim_checkout_saga
from apps.idempotency.models import IdempotencyRecord
from apps.inventory.models import FulfilmentNode, Inventory, SKU
from apps.inventory.services import reserve_stock
from apps.reservations.models import Reservation, ReservationItem


pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.skipif(connection.vendor != "postgresql", reason="PostgreSQL row locks are required"),
]


def _active_reservation():
    client_id = f"checkout-race-{uuid4()}"
    node = FulfilmentNode.objects.create(
        code=f"CHECKOUT-RACE-{uuid4().hex[:8]}", name="Checkout race node", node_type="WAREHOUSE"
    )
    sku = SKU.objects.create(sku_code=f"CHECKOUT-RACE-{uuid4().hex[:8]}", name="Race item")
    inventory = Inventory.objects.create(
        fulfilment_node=node, sku=sku, initial_qty=2, available_qty=2
    )
    record = IdempotencyRecord.objects.create(
        client_id=client_id,
        idempotency_key=uuid4().hex,
        method="POST",
        request_path="/api/reservations/",
        request_hash=uuid4().hex * 2,
        response_status=202,
        response_body={"status": "PENDING"},
        expires_at=timezone.now() + timedelta(days=1),
    )
    reservation = Reservation.objects.create(customer_id=client_id, idempotency_record=record)
    ReservationItem.objects.create(
        reservation=reservation,
        sku=sku,
        requested_quantity=1,
        unit_price_minor=100,
        currency="USD",
    )
    reserve_stock(reservation)
    return reservation.pk, client_id, inventory.pk


def _checkout_at_barrier(barrier, reservation_id, client_id, key):
    close_old_connections()
    try:
        barrier.wait(timeout=10)
        response = APIClient().post(
            "/api/checkout/",
            {"reservation_id": str(reservation_id)},
            format="json",
            HTTP_IDEMPOTENCY_KEY=key,
            HTTP_X_CLIENT_ID=client_id,
        )
        return response.status_code, response.data
    finally:
        connections.close_all()


def test_concurrent_checkout_requests_create_one_saga():
    reservation_id, client_id, inventory_id = _active_reservation()
    barrier = Barrier(3)
    key = f"same-checkout-{uuid4()}"
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(_checkout_at_barrier, barrier, reservation_id, client_id, key)
            for _ in range(2)
        ]
        barrier.wait(timeout=10)
        responses = [future.result(timeout=30) for future in futures]

    assert [code for code, _ in responses] == [202, 202]
    assert responses[0][1] == responses[1][1]
    assert CheckoutSaga.objects.filter(reservation_id=reservation_id).count() == 1
    inventory = Inventory.objects.get(pk=inventory_id)
    assert (inventory.sold_qty, inventory.reserved_qty, inventory.available_qty) == (0, 1, 1)
    assert inventory.sold_qty + inventory.reserved_qty + inventory.available_qty == inventory.initial_qty


def test_different_keys_cannot_start_two_checkouts_for_one_reservation():
    reservation_id, client_id, _ = _active_reservation()
    barrier = Barrier(3)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(
                _checkout_at_barrier,
                barrier,
                reservation_id,
                client_id,
                f"distinct-key-{uuid4()}",
            )
            for _ in range(2)
        ]
        barrier.wait(timeout=10)
        responses = [future.result(timeout=30) for future in futures]

    assert sorted(code for code, _ in responses) == [202, 409]
    assert CheckoutSaga.objects.filter(reservation_id=reservation_id).count() == 1


def _claim_at_barrier(barrier, saga_id):
    close_old_connections()
    try:
        barrier.wait(timeout=10)
        return claim_checkout_saga(saga_id)
    finally:
        connections.close_all()


def test_two_workers_cannot_acquire_the_same_active_saga_lease():
    reservation_id, client_id, _ = _active_reservation()
    response = APIClient().post(
        "/api/checkout/",
        {"reservation_id": str(reservation_id)},
        format="json",
        HTTP_IDEMPOTENCY_KEY=f"lease-checkout-{uuid4()}",
        HTTP_X_CLIENT_ID=client_id,
    )
    assert response.status_code == 202
    saga_id = response.data["checkout_id"]
    barrier = Barrier(3)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(_claim_at_barrier, barrier, saga_id) for _ in range(2)]
        barrier.wait(timeout=10)
        claims = [future.result(timeout=30) for future in futures]

    assert sum(claim is not None for claim in claims) == 1
    assert CheckoutSaga.objects.get(pk=saga_id).lease_owner is not None
