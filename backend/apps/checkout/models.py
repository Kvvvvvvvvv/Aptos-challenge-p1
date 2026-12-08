"""Persisted checkout saga state and transition audit events."""
import uuid

from django.db import models
from django.db.models import Q


class CheckoutSaga(models.Model):
    class State(models.TextChoices):
        STARTED = "STARTED", "Started"
        PAYMENT_PENDING = "PAYMENT_PENDING", "Payment pending"
        PAYMENT_UNKNOWN = "PAYMENT_UNKNOWN", "Payment outcome unknown"
        PAYMENT_SUCCEEDED = "PAYMENT_SUCCEEDED", "Payment succeeded"
        PAYMENT_FAILED = "PAYMENT_FAILED", "Payment declined"
        INVENTORY_CONFIRM_PENDING = "INVENTORY_CONFIRM_PENDING", "Inventory confirmation pending"
        COMPLETED = "COMPLETED", "Completed"
        COMPENSATION_PENDING = "COMPENSATION_PENDING", "Compensation pending"
        COMPENSATED = "COMPENSATED", "Compensated"
        MANUAL_REVIEW = "MANUAL_REVIEW", "Manual review required"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    reservation = models.OneToOneField(
        "reservations.Reservation", on_delete=models.PROTECT, related_name="checkout_saga"
    )
    idempotency_record = models.OneToOneField(
        "idempotency.IdempotencyRecord", on_delete=models.PROTECT, related_name="checkout_saga"
    )
    state = models.CharField(max_length=32, choices=State.choices, default=State.STARTED)
    retry_count = models.PositiveIntegerField(default=0)
    last_error_code = models.CharField(max_length=80, null=True, blank=True)
    next_retry_at = models.DateTimeField(null=True, blank=True)
    lease_owner = models.CharField(max_length=120, null=True, blank=True)
    lease_until = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "checkout_saga"
        constraints = [
            models.CheckConstraint(
                condition=Q(state__in=[
                    "STARTED", "PAYMENT_PENDING", "PAYMENT_UNKNOWN", "PAYMENT_SUCCEEDED",
                    "PAYMENT_FAILED", "INVENTORY_CONFIRM_PENDING", "COMPLETED",
                    "COMPENSATION_PENDING", "COMPENSATED", "MANUAL_REVIEW",
                ]),
                name="checkout_saga_state_valid",
            ),
            models.CheckConstraint(condition=Q(retry_count__gte=0), name="checkout_retry_nonnegative"),
        ]
        indexes = [
            models.Index(fields=["state", "next_retry_at"], name="checkout_retry_idx"),
            models.Index(fields=["lease_until"], name="checkout_lease_idx"),
        ]


class CheckoutEvent(models.Model):
    """Append-only record of externally meaningful saga transitions."""

    class EventType(models.TextChoices):
        CHECKOUT_STARTED = "CHECKOUT_STARTED", "Checkout started"
        PAYMENT_REQUESTED = "PAYMENT_REQUESTED", "Payment requested"
        PAYMENT_UNKNOWN = "PAYMENT_UNKNOWN", "Payment outcome unknown"
        PAYMENT_SUCCEEDED = "PAYMENT_SUCCEEDED", "Payment succeeded"
        PAYMENT_DECLINED = "PAYMENT_DECLINED", "Payment declined"
        INVENTORY_CONFIRMED = "INVENTORY_CONFIRMED", "Inventory confirmed"
        COMPENSATION_REQUESTED = "COMPENSATION_REQUESTED", "Compensation requested"
        CHECKOUT_COMPLETED = "CHECKOUT_COMPLETED", "Checkout completed"
        COMPENSATED = "COMPENSATED", "Checkout compensated"
        MANUAL_REVIEW = "MANUAL_REVIEW", "Manual review required"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    saga = models.ForeignKey(CheckoutSaga, on_delete=models.PROTECT, related_name="events")
    event_type = models.CharField(max_length=40, choices=EventType.choices)
    operation_ref = models.UUIDField(default=uuid.uuid4)
    occurred_at = models.DateTimeField(auto_now_add=True)
    metadata = models.JSONField(default=dict, blank=True)

    class Meta:
        db_table = "checkout_event"
        constraints = [
            models.UniqueConstraint(
                fields=["saga", "event_type", "operation_ref"], name="checkout_event_operation_unique"
            )
        ]
        indexes = [models.Index(fields=["saga", "occurred_at"], name="checkout_event_time_idx")]
