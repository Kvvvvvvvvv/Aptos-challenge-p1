from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from uuid import uuid4

import pytest
from django.db import close_old_connections, connection, connections
from django.utils import timezone

from apps.idempotency.models import IdempotencyRecord
from apps.inventory.models import FulfilmentNode, Inventory, SKU
from apps.inventory.services import InsufficientStock, StockAssignment, reserve_stock
from apps.reservations.models import Reservation, ReservationItem


pytestmark = [pytest.mark.django_db(transaction=True)]


def _reserve_at_barrier(barrier, reservation_id, inventory_id):
    close_old_connections()
    try:
        barrier.wait(timeout=10)
        reserve_stock(
            reservation_id,
            [StockAssignment(inventory_id, 1)],
            action_id=uuid4(),
        )
        return "reserved"
    except InsufficientStock:
        return "insufficient"
    finally:
        connections.close_all()


@pytest.mark.skipif(connection.vendor != "postgresql", reason="PostgreSQL row-lock behavior is required")
def test_two_replicas_racing_for_last_unit_only_allow_one_reservation():
    node = FulfilmentNode.objects.create(code="RACE-01", name="Race node", node_type="WAREHOUSE")
    sku = SKU.objects.create(sku="RACE-SKU", currency="USD")
    inventory = Inventory.objects.create(
        fulfilment_node=node, sku=sku, initial_qty=1, available_qty=1
    )
    reservations = []
    for suffix in ("a", "b"):
        record = IdempotencyRecord.objects.create(
            client_scope="race-client",
            key=f"race-{suffix}-{uuid4().hex}",
            method="POST",
            route="/api/reservations",
            request_hash=(suffix * 64)[:64],
            response_status=202,
            response_body={"status": "PENDING"},
            expires_at=timezone.now() + timedelta(days=1),
        )
        reservation = Reservation.objects.create(idempotency_record=record)
        ReservationItem.objects.create(
            reservation=reservation,
            sku=sku,
            requested_qty=1,
            unit_price_minor=sku.unit_price_minor,
            currency=sku.currency,
        )
        reservations.append(reservation.pk)

    # This barrier only aligns test starts; PostgreSQL row locks determine the winner.
    barrier = Barrier(3)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(_reserve_at_barrier, barrier, reservation_id, inventory.pk)
            for reservation_id in reservations
        ]
        barrier.wait(timeout=10)
        outcomes = [future.result(timeout=20) for future in futures]

    inventory.refresh_from_db()
    assert sorted(outcomes) == ["insufficient", "reserved"]
    assert (inventory.sold_qty, inventory.reserved_qty, inventory.available_qty) == (0, 1, 0)
    assert inventory.sold_qty + inventory.reserved_qty + inventory.available_qty == inventory.initial_qty
    assert inventory.reserved_qty >= 0 and inventory.available_qty >= 0
    assert inventory.safety_stock_qty <= inventory.available_qty
    assert inventory.movements.count() == 1
