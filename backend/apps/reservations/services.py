"""Reservation-level state transitions that coordinate inventory services."""
from uuid import UUID

from django.db import transaction
from django.db.models.functions import Now

from apps.audit.models import ReservationAuditEvent
from apps.audit.services import record_reservation_event
from apps.inventory.services import InvalidReservationState, release_stock
from apps.reservations.models import Reservation


class ReservationExpired(Exception):
    """The active hold passed its database expiry time."""


@transaction.atomic
def cancel_reservation(reservation_id: UUID, *, operation_ref: UUID) -> bool:
    """Cancel an active hold, atomically releasing all allocated inventory.

    Returns False if the reservation was already cancelled. Other terminal or
    non-active states are rejected so expired/checkout-owned stock is untouched.
    """
    reservation = Reservation.objects.select_for_update().get(pk=reservation_id)
    if reservation.status == Reservation.Status.CANCELLED:
        return False
    if reservation.status == Reservation.Status.EXPIRED:
        raise ReservationExpired
    if reservation.status != Reservation.Status.ACTIVE:
        raise InvalidReservationState(
            f"Only ACTIVE reservations can be cancelled; current status is {reservation.status}."
        )
    db_now = Reservation.objects.filter(pk=reservation.pk).annotate(db_now=Now()).values_list(
        "db_now", flat=True
    ).get()
    if reservation.expires_at is None or reservation.expires_at <= db_now:
        raise ReservationExpired
    return release_stock(
        reservation,
        terminal_status=Reservation.Status.CANCELLED,
        audit_operation_ref=operation_ref,
    )


@transaction.atomic
def mark_checkout_pending(reservation_id: UUID, *, operation_ref: UUID | None = None) -> bool:
    """Transfer an unexpired active hold to checkout ownership (no checkout work)."""
    reservation = Reservation.objects.select_for_update().get(pk=reservation_id)
    if reservation.status == Reservation.Status.CHECKOUT_PENDING:
        return False
    if reservation.status != Reservation.Status.ACTIVE:
        raise InvalidReservationState(
            f"Only ACTIVE reservations can enter CHECKOUT_PENDING; current status is {reservation.status}."
        )
    db_now = Reservation.objects.filter(pk=reservation.pk).annotate(db_now=Now()).values_list(
        "db_now", flat=True
    ).get()
    if reservation.expires_at is None or reservation.expires_at <= db_now:
        raise ReservationExpired
    reservation.status = Reservation.Status.CHECKOUT_PENDING
    reservation.save(update_fields=["status", "updated_at"])
    record_reservation_event(
        reservation,
        ReservationAuditEvent.EventType.CHECKOUT_PENDING,
        operation_ref or reservation.pk,
    )
    return True
