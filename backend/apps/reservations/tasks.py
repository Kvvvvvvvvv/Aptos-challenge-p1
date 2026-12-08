"""Idempotent Celery tasks for creating and expiring reservation holds."""
from celery import shared_task
from django.db.models.functions import Now

from apps.inventory.services import (
    InsufficientStock,
    InvalidReservationState,
    release_stock,
    reserve_stock,
)
from apps.reservations.models import Reservation


@shared_task(name="apps.reservations.tasks.create_reservation_hold", acks_late=True)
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
    return Reservation.objects.only("status").get(pk=reservation_id).status


@shared_task(name="apps.reservations.tasks.expire_reservation", acks_late=True)
def expire_reservation(reservation_id, payload=None):
    return release_stock(reservation_id, terminal_status=Reservation.Status.EXPIRED)


@shared_task(name="apps.reservations.tasks.expire_due_reservations", acks_late=True)
def expire_due_reservations(batch_size=250):
    due_ids = list(
        Reservation.objects.filter(
            status=Reservation.Status.ACTIVE,
            expires_at__lte=Now(),
        ).order_by("expires_at", "pk").values_list("pk", flat=True)[:batch_size]
    )
    expired = 0
    for reservation_id in due_ids:
        try:
            expired += bool(
                release_stock(reservation_id, terminal_status=Reservation.Status.EXPIRED)
            )
        except InvalidReservationState:
            # A confirmation or cancellation may have won after the due scan.
            # The locked current state makes the competing terminal transition safe.
            continue
    return expired
