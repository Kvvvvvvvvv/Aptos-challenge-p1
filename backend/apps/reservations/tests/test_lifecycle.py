from datetime import timedelta
from uuid import uuid4

import pytest
from celery.exceptions import Retry
from django.db import OperationalError
from django.utils import timezone

from apps.audit.models import ReservationAuditEvent
from apps.idempotency.models import IdempotencyRecord, OutboxEvent
from apps.inventory.models import FulfilmentNode, Inventory, InventoryMovement, SKU
from apps.inventory.services import InvalidReservationState, reserve_stock
from apps.reservations.models import Reservation, ReservationItem
from apps.reservations.services import (
    ReservationExpired,
    cancel_reservation,
    mark_checkout_pending,
)
from apps.reservations import tasks
from apps.reservations.tasks import expire_due_reservations, requeue_stale_pending_reservations


pytestmark = pytest.mark.django_db


def _make_reservation_expired(reservation):
    held_at = timezone.now() - timedelta(minutes=6)
    Reservation.objects.filter(pk=reservation.pk).update(
        held_at=held_at,
        expires_at=held_at + timedelta(minutes=5),
    )


@pytest.fixture
def active_reservation():
    node = FulfilmentNode.objects.create(code="LIFE-WH", name="Lifecycle warehouse", node_type="WAREHOUSE")
    sku = SKU.objects.create(sku_code="LIFE-SKU", name="Lifecycle item")
    inventory = Inventory.objects.create(fulfilment_node=node, sku=sku, initial_qty=10, available_qty=10)
    idem = IdempotencyRecord.objects.create(
        client_id="lifecycle-client",
        idempotency_key=uuid4().hex,
        method="POST",
        request_path="/api/reservations/",
        request_hash=uuid4().hex * 2,
        response_status=202,
        response_body={"status": "PENDING"},
        expires_at=timezone.now() + timedelta(days=1),
    )
    reservation = Reservation.objects.create(idempotency_record=idem)
    ReservationItem.objects.create(
        reservation=reservation,
        sku=sku,
        requested_quantity=3,
        unit_price_minor=sku.unit_price_minor,
        currency=sku.currency,
    )
    reserve_stock(reservation)
    return reservation, inventory


def test_cancelled_transition_releases_stock_and_is_idempotent(active_reservation):
    reservation, inventory = active_reservation
    operation_ref = uuid4()

    assert cancel_reservation(reservation.pk, operation_ref=operation_ref) is True
    assert cancel_reservation(reservation.pk, operation_ref=uuid4()) is False

    reservation.refresh_from_db()
    inventory.refresh_from_db()
    assert reservation.status == Reservation.Status.CANCELLED
    assert (inventory.available_qty, inventory.reserved_qty) == (10, 0)
    assert inventory.movements.filter(movement_type=InventoryMovement.MovementType.RELEASE).count() == 1
    assert reservation.audit_events.filter(event_type=ReservationAuditEvent.EventType.CANCELLED).count() == 1


def test_cancel_after_expiry_is_rejected_without_releasing_stock(active_reservation):
    reservation, inventory = active_reservation
    _make_reservation_expired(reservation)

    with pytest.raises(ReservationExpired):
        cancel_reservation(reservation.pk, operation_ref=uuid4())

    inventory.refresh_from_db()
    reservation.refresh_from_db()
    assert reservation.status == Reservation.Status.ACTIVE
    assert inventory.reserved_qty == 3
    assert inventory.movements.filter(movement_type=InventoryMovement.MovementType.RELEASE).count() == 0


def test_expiry_releases_stock_marks_expired_and_retries_safely(active_reservation):
    reservation, inventory = active_reservation
    _make_reservation_expired(reservation)

    assert expire_due_reservations() == 1
    assert expire_due_reservations() == 0

    reservation.refresh_from_db()
    inventory.refresh_from_db()
    assert reservation.status == Reservation.Status.EXPIRED
    assert (inventory.available_qty, inventory.reserved_qty) == (10, 0)
    assert inventory.movements.filter(movement_type=InventoryMovement.MovementType.RELEASE).count() == 1
    assert reservation.audit_events.filter(event_type=ReservationAuditEvent.EventType.EXPIRED).count() == 1


def test_checkout_pending_is_not_expired_or_cancelled(active_reservation):
    reservation, inventory = active_reservation
    assert mark_checkout_pending(reservation.pk) is True
    _make_reservation_expired(reservation)

    assert expire_due_reservations() == 0
    reservation.refresh_from_db()
    inventory.refresh_from_db()
    assert reservation.status == Reservation.Status.CHECKOUT_PENDING
    assert inventory.reserved_qty == 3
    with pytest.raises(InvalidReservationState):
        cancel_reservation(reservation.pk, operation_ref=uuid4())


def test_pending_reservation_cannot_be_cancelled_or_transferred():
    idem = IdempotencyRecord.objects.create(
        client_id="pending-client",
        idempotency_key=uuid4().hex,
        method="POST",
        request_path="/api/reservations/",
        request_hash=uuid4().hex * 2,
        response_status=202,
        response_body={"status": "PENDING"},
        expires_at=timezone.now() + timedelta(days=1),
    )
    reservation = Reservation.objects.create(idempotency_record=idem)

    with pytest.raises(InvalidReservationState):
        cancel_reservation(reservation.pk, operation_ref=uuid4())
    with pytest.raises(InvalidReservationState):
        mark_checkout_pending(reservation.pk)


def test_expiry_task_retries_a_transient_database_failure(active_reservation, monkeypatch):
    reservation, inventory = active_reservation
    _make_reservation_expired(reservation)
    actual_release = tasks.release_stock
    attempts = 0

    def fail_once(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise OperationalError("temporary connection drop")
        return actual_release(*args, **kwargs)

    monkeypatch.setattr(tasks, "release_stock", fail_once)
    with pytest.raises(Retry):
        expire_due_reservations.apply(throw=True)
    assert attempts == 1
    result = expire_due_reservations.apply(throw=True)

    assert result.get() == 1
    assert attempts == 2
    reservation.refresh_from_db()
    inventory.refresh_from_db()
    assert reservation.status == Reservation.Status.EXPIRED
    assert inventory.reserved_qty == 0


def test_stale_pending_recovery_requeues_work_once_per_lease():
    node = FulfilmentNode.objects.create(code="REC-WH", name="Recovery warehouse", node_type="WAREHOUSE")
    sku = SKU.objects.create(sku_code="REC-SKU", name="Recovery item")
    Inventory.objects.create(fulfilment_node=node, sku=sku, initial_qty=5, available_qty=5)
    original_payload = {"preferred_node_ids": [node.pk]}
    idem = IdempotencyRecord.objects.create(
        client_id="recovery-client",
        idempotency_key=uuid4().hex,
        method="POST",
        request_path="/api/reservations/",
        request_hash=uuid4().hex * 2,
        response_status=202,
        response_body={"status": "PENDING"},
        expires_at=timezone.now() + timedelta(days=1),
        lease_until=timezone.now() - timedelta(seconds=1),
    )
    reservation = Reservation.objects.create(idempotency_record=idem)
    ReservationItem.objects.create(
        reservation=reservation,
        sku=sku,
        requested_quantity=1,
        unit_price_minor=sku.unit_price_minor,
        currency=sku.currency,
    )
    Reservation.objects.filter(pk=reservation.pk).update(created_at=timezone.now() - timedelta(minutes=2))
    OutboxEvent.objects.create(
        task_name="apps.reservations.tasks.create_reservation_hold",
        aggregate_type="reservation",
        aggregate_id=reservation.pk,
        payload=original_payload,
        available_at=timezone.now() - timedelta(minutes=1),
        published_at=timezone.now() - timedelta(seconds=30),
    )

    assert requeue_stale_pending_reservations() == 1
    assert requeue_stale_pending_reservations() == 0
    assert OutboxEvent.objects.filter(aggregate_id=reservation.pk).count() == 2
    idem.refresh_from_db()
    assert idem.lease_until > timezone.now()
    assert OutboxEvent.objects.filter(aggregate_id=reservation.pk).latest("created_at").payload == original_payload
