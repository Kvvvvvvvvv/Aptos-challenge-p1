"""Shared idempotency keys used by write operations across API replicas."""
import uuid

from django.db import models
from django.db.models import Q


class IdempotencyRecord(models.Model):
    class State(models.TextChoices):
        PROCESSING = "PROCESSING", "Processing"
        COMPLETED = "COMPLETED", "Completed"
        FAILED_FINAL = "FAILED_FINAL", "Failed"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    client_scope = models.CharField(max_length=160)
    key = models.CharField(max_length=255)
    method = models.CharField(max_length=8)
    route = models.CharField(max_length=240)
    request_hash = models.CharField(max_length=64)
    state = models.CharField(max_length=16, choices=State.choices, default=State.PROCESSING)
    operation_ref = models.UUIDField(null=True, blank=True)
    response_status = models.PositiveSmallIntegerField(null=True, blank=True)
    response_body = models.JSONField(null=True, blank=True)
    lease_until = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    expires_at = models.DateTimeField()

    class Meta:
        db_table = "idempotency_record"
        constraints = [
            models.UniqueConstraint(fields=["client_scope", "key"], name="idempotency_scope_key_unique"),
            models.CheckConstraint(
                condition=Q(state__in=["PROCESSING", "COMPLETED", "FAILED_FINAL"]),
                name="idempotency_state_valid",
            ),
            models.CheckConstraint(
                condition=Q(response_status__isnull=True)
                | Q(response_status__gte=100, response_status__lte=599),
                name="idempotency_response_status_range",
            ),
        ]
        indexes = [models.Index(fields=["state", "lease_until"], name="idempotency_lease_idx")]

    def __str__(self) -> str:
        return f"{self.method} {self.route} [{self.state}]"
