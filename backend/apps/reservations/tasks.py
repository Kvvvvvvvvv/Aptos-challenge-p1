"""Idempotent Celery tasks for creating and expiring reservation holds."""
from datetime import timedelta

from celery import shared_task
from django.db import InterfaceError, OperationalError, transaction
from django.db.models import Q
from django.db.models.functions import Now

from apps.idempotency.models import IdempotencyRecord, OutboxEvent
from apps.inventory.services import (
    InsufficientStock,
    InvalidReservationState,
    release_stock,
    reserve_stock,
)
from apps.reservations.models import Reservation

_RETRYABLE_DB_ERRORS = (OperationalError, InterfaceError)


@shared_task(
    name="apps.reservations.tasks.create_reservation_hold",
    acks_late=True,
    reject_on_worker_lost=True,
    autoretry_for=_RETRYABLE_DB_ERRORS,
    retry_backoff=True,
    retry_kwargs={"max_retries": 8},
)
def create_reservation_hold(reservation_id, payload=None):
    try:
        reserve_stock(
            reservation_id,
            preferred_node_ids=(payload or {}).get("preferred_node_ids"),
        )
    except InsufficientStock:
        # The service has atomically persisted REJECTED after rolling back all
        # stock changes. This is a terminal task result, not a retry condition.
        return "REJECTED"
    except InvalidReservationState:
        current = Reservation.objects.only("status").get(pk=reservation_id)
        if current.status != Reservation.Status.PENDING:
            return current.status
        raise
    return Reservation.objects.only("status").get(pk=reservation_id).status


@shared_task(
    name="apps.reservations.tasks.expire_reservation",
    acks_late=True,
    reject_on_worker_lost=True,
    autoretry_for=_RETRYABLE_DB_ERRORS,
    retry_backoff=True,
    retry_kwargs={"max_retries": 8},
)
def expire_reservation(reservation_id, payload=None):
    return release_stock(reservation_id, terminal_status=Reservation.Status.EXPIRED)


@shared_task(
    name="apps.reservations.tasks.expire_due_reservations",
    acks_late=True,
    reject_on_worker_lost=True,
    autoretry_for=_RETRYABLE_DB_ERRORS,
    retry_backoff=True,
    retry_kwargs={"max_retries": 8},
)
def expire_due_reservations(batch_size=250):
    expired = 0
    with transaction.atomic():
        due_ids = list(
            Reservation.objects.select_for_update(skip_locked=True)
            .filter(status=Reservation.Status.ACTIVE, expires_at__lte=Now())
            .order_by("expires_at", "pk")
            .values_list("pk", flat=True)[:batch_size]
        )
        for reservation_id in due_ids:
            try:
                expired += bool(
                    release_stock(reservation_id, terminal_status=Reservation.Status.EXPIRED)
                )
            except InvalidReservationState:
                # The release service locks and rechecks the current state and
                # database expiry; a state transition may have won the race.
                continue
    return expired


@shared_task(
    name="apps.reservations.tasks.requeue_stale_pending_reservations",
    acks_late=True,
    reject_on_worker_lost=True,
    autoretry_for=_RETRYABLE_DB_ERRORS,
    retry_backoff=True,
    retry_kwargs={"max_retries": 8},
)
def requeue_stale_pending_reservations(batch_size=100, lease_seconds=30):
    """Reissue durable work when a pending reservation outlives its worker lease."""
    requeued = 0
    with transaction.atomic():
        reservations = list(
            Reservation.objects.select_for_update(skip_locked=True)
            .filter(
                status=Reservation.Status.PENDING,
                created_at__lte=Now() - timedelta(seconds=lease_seconds),
            )
            .order_by("created_at", "pk")[:batch_size]
        )
        for reservation in reservations:
            record = (
                IdempotencyRecord.objects.select_for_update()
                .filter(pk=reservation.idempotency_record_id, state=IdempotencyRecord.State.PROCESSING)
                .filter(Q(lease_until__isnull=True) | Q(lease_until__lte=Now()))
                .first()
            )
            if record is None:
                continue
            payload = (
                OutboxEvent.objects.filter(
                    aggregate_type="reservation",
                    aggregate_id=reservation.pk,
                    task_name="apps.reservations.tasks.create_reservation_hold",
                )
                .order_by("-created_at", "-pk")
                .values_list("payload", flat=True)
                .first()
                or {}
            )
            OutboxEvent.objects.create(
                task_name="apps.reservations.tasks.create_reservation_hold",
                aggregate_type="reservation",
                aggregate_id=reservation.pk,
                payload=payload,
                available_at=Now(),
            )
            IdempotencyRecord.objects.filter(pk=record.pk).update(
                lease_until=Now() + timedelta(seconds=lease_seconds), updated_at=Now()
            )
            requeued += 1
    return requeued
