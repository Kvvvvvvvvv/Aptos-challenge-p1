"""Transactional helpers for durable reservation lifecycle audit events."""
from uuid import UUID

from apps.audit.models import ReservationAuditEvent
from apps.reservations.models import Reservation


def record_reservation_event(
    reservation: Reservation,
    event_type: str,
    operation_ref: UUID,
    *,
    metadata: dict | None = None,
) -> ReservationAuditEvent:
    """Create one persistent event; stable event keys make retries harmless."""
    event, _ = ReservationAuditEvent.objects.get_or_create(
        reservation=reservation,
        event_type=event_type,
        operation_ref=operation_ref,
        defaults={"metadata": metadata or {}},
    )
    return event
