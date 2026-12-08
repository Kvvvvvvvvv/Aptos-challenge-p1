"""Payment intent and durable local ledger for the assessment mock provider."""
import uuid

from django.db import models
from django.db.models import Q


class Payment(models.Model):
    class Status(models.TextChoices):
        PENDING = "PENDING", "Pending"
        UNKNOWN = "UNKNOWN", "Unknown outcome"
        SUCCEEDED = "SUCCEEDED", "Succeeded"
        DECLINED = "DECLINED", "Declined"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    saga = models.OneToOneField("checkout.CheckoutSaga", on_delete=models.PROTECT, related_name="payment")
    provider_reference = models.CharField(max_length=120, null=True, blank=True, unique=True)
    provider_idempotency_key = models.CharField(max_length=160, unique=True)
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    currency = models.CharField(max_length=3)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING)
    provider_response = models.JSONField(default=dict, blank=True)
    failure_reason = models.CharField(max_length=160, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "payment"
        constraints = [
            models.CheckConstraint(condition=Q(amount__gte=0), name="payment_amount_nonnegative"),
            models.CheckConstraint(
                condition=Q(status__in=["PENDING", "UNKNOWN", "SUCCEEDED", "DECLINED"]),
                name="payment_status_valid",
            ),
        ]
        indexes = [models.Index(fields=["status", "updated_at"], name="payment_status_time_idx")]


class MockProviderTransaction(models.Model):
    """Provider-side idempotency ledger used only by the local mock adapter."""

    class Status(models.TextChoices):
        PENDING = "PENDING", "Unknown and awaiting reconciliation"
        SUCCEEDED = "SUCCEEDED", "Succeeded"
        DECLINED = "DECLINED", "Declined"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    provider_reference = models.CharField(max_length=120, unique=True)
    provider_idempotency_key = models.CharField(max_length=160, unique=True)
    status = models.CharField(max_length=16, choices=Status.choices)
    resolution_status = models.CharField(max_length=16, null=True, blank=True)
    reconciliation_count = models.PositiveIntegerField(default=0)
    response = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "mock_provider_transaction"
        constraints = [
            models.CheckConstraint(
                condition=Q(status__in=["PENDING", "SUCCEEDED", "DECLINED"]),
                name="mock_payment_status_valid",
            ),
            models.CheckConstraint(
                condition=Q(resolution_status__isnull=True)
                | Q(resolution_status__in=["SUCCEEDED", "DECLINED"]),
                name="mock_payment_resolution_valid",
            ),
        ]
