"""Idempotent request records and durable Celery dispatch events."""
import uuid

from django.db import models
from django.db.models import Q


class IdempotencyRecord(models.Model):
    class State(models.TextChoices):
        PROCESSING = "PROCESSING", "Processing"
        COMPLETED = "COMPLETED", "Completed"
        FAILED_FINAL = "FAILED_FINAL", "Failed"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    client_id = models.CharField(max_length=160)
    idempotency_key = models.CharField(max_length=255)
    method = models.CharField(max_length=8)
    request_path = models.CharField(max_length=240)
    request_hash = models.CharField(max_length=64)
    response_status = models.PositiveSmallIntegerField(null=True, blank=True)
    response_body = models.JSONField(null=True, blank=True)
    state = models.CharField(max_length=16, choices=State.choices, default=State.PROCESSING)
    operation_ref = models.UUIDField(null=True, blank=True)
    lease_until = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    expires_at = models.DateTimeField()

    class Meta:
        db_table = "idempotency_record"
        constraints = [
            models.UniqueConstraint(
                fields=["client_id", "method", "request_path", "idempotency_key"],
                name="idempotency_scope_key_unique",
            ),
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
        return f"{self.method} {self.request_path} [{self.state}]"


class OutboxEvent(models.Model):
    """A task intent committed with the domain change that requires it."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    task_name = models.CharField(max_length=160)
    aggregate_type = models.CharField(max_length=40)
    aggregate_id = models.UUIDField()
    payload = models.JSONField(default=dict)
    available_at = models.DateTimeField()
    published_at = models.DateTimeField(null=True, blank=True)
    claim_until = models.DateTimeField(null=True, blank=True)
    attempt_count = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "outbox_event"
        constraints = [
            models.CheckConstraint(condition=Q(attempt_count__gte=0), name="outbox_attempts_nonnegative"),
        ]
        indexes = [
            models.Index(
                fields=["available_at", "created_at"],
                condition=Q(published_at__isnull=True),
                name="outbox_unpublished_idx",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.task_name} [{self.aggregate_id}]"
