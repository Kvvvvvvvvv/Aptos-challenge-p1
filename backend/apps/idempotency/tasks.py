"""Retryable publisher for PostgreSQL outbox events."""
import logging
from datetime import timedelta

from celery import shared_task
from django.db import transaction
from django.db.models import F, Q
from django.db.models.functions import Now
from django.utils import timezone

from apps.idempotency.models import OutboxEvent
from config.celery import app

logger = logging.getLogger(__name__)


@shared_task(name="apps.idempotency.tasks.dispatch_outbox_batch")
def dispatch_outbox_batch(batch_size=100):
    """Publish due rows at least once; consumers use stable operation keys."""
    with transaction.atomic():
        events = list(
            OutboxEvent.objects.select_for_update(skip_locked=True)
            .filter(published_at__isnull=True, available_at__lte=Now())
            .filter(Q(claim_until__isnull=True) | Q(claim_until__lte=Now()))
            .order_by("created_at", "pk")[:batch_size]
        )
        claim_until = timezone.now() + timedelta(seconds=60)
        for event in events:
            event.claim_until = claim_until
        OutboxEvent.objects.bulk_update(events, ["claim_until"])

    for event in events:
        try:
            app.send_task(
                event.task_name,
                args=[str(event.aggregate_id), event.payload],
                task_id=str(event.pk),
            )
        except Exception:
            logger.exception("Could not publish outbox event %s", event.pk)
            delay = min(300, 2 ** min(event.attempt_count + 1, 8))
            OutboxEvent.objects.filter(pk=event.pk, published_at__isnull=True).update(
                attempt_count=F("attempt_count") + 1,
                claim_until=None,
                available_at=timezone.now() + timedelta(seconds=delay),
            )
        else:
            OutboxEvent.objects.filter(pk=event.pk, published_at__isnull=True).update(
                published_at=Now(), claim_until=None
            )
    return len(events)
