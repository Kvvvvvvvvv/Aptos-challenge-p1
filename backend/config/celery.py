"""Celery app configuration; PostgreSQL remains the system of record."""
import os
from celery import Celery

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings.development")
app = Celery("aptos_inventory")
app.config_from_object("django.conf:settings", namespace="CELERY")
app.conf.broker_url = os.getenv("CELERY_BROKER_URL", "redis://redis:6379/0")
app.conf.task_default_queue = "default"
app.conf.task_queues = None  # Define named queues as task modules are introduced.
app.conf.task_routes = {
    "apps.reservations.tasks.requeue_stale_pending_reservations": {"queue": "recovery"},
    "apps.checkout.tasks.recover_checkout_sagas": {"queue": "recovery"},
}
app.conf.beat_schedule = {
    "publish-database-outbox": {
        "task": "apps.idempotency.tasks.dispatch_outbox_batch",
        "schedule": 2.0,
    },
    "expire-due-reservations": {
        "task": "apps.reservations.tasks.expire_due_reservations",
        "schedule": 5.0,
    },
    "requeue-stale-pending-reservations": {
        "task": "apps.reservations.tasks.requeue_stale_pending_reservations",
        "schedule": 15.0,
    },
    "recover-checkout-sagas": {
        "task": "apps.checkout.tasks.recover_checkout_sagas",
        "schedule": 15.0,
    },
}
app.autodiscover_tasks()
