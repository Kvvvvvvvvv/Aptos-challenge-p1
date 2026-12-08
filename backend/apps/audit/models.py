"""Persistent reservation lifecycle audit records."""
import uuid

from django.db import models


class ReservationAuditEvent(models.Model):
    class EventType(models.TextChoices):
        CREATED = "RESERVATION_CREATED", "Reservation created"
        ACTIVATED = "RESERVATION_ACTIVATED", "Reservation activated"
        REJECTED = "RESERVATION_REJECTED", "Reservation rejected"
        CANCELLED = "RESERVATION_CANCELLED", "Reservation cancelled"
        EXPIRED = "RESERVATION_EXPIRED", "Reservation expired"
        CHECKOUT_PENDING = "RESERVATION_CHECKOUT_PENDING", "Reservation transferred to checkout"
        CONFIRMED = "RESERVATION_CONFIRMED", "Reservation confirmed"
        COMPENSATED = "RESERVATION_COMPENSATED", "Reservation compensated"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    reservation = models.ForeignKey(
        "reservations.Reservation",
        on_delete=models.PROTECT,
        related_name="audit_events",
    )
    event_type = models.CharField(max_length=40, choices=EventType.choices)
    operation_ref = models.UUIDField()
    occurred_at = models.DateTimeField(auto_now_add=True)
    metadata = models.JSONField(default=dict, blank=True)

    class Meta:
        db_table = "reservation_audit_event"
        constraints = [
            models.UniqueConstraint(
                fields=["reservation", "event_type", "operation_ref"],
                name="reservation_audit_operation_unique",
            ),
        ]
        indexes = [models.Index(fields=["reservation", "occurred_at"], name="reservation_audit_time_idx")]

    def __str__(self) -> str:
        return f"{self.event_type} [{self.reservation_id}]"
