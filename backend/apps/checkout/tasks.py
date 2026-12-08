"""Restart-safe checkout saga processing and recovery tasks."""
from celery import shared_task
from django.db import InterfaceError, OperationalError

from apps.checkout.models import CheckoutSaga
from apps.checkout.services import (
    apply_provider_result,
    claim_checkout_saga,
    compensate_declined_checkout,
    complete_successful_checkout,
    note_provider_unknown,
    recover_stale_checkout_sagas,
)
from apps.payments.providers import ProviderTimeout, get_payment_provider

_RETRYABLE_DB_ERRORS = (OperationalError, InterfaceError)


@shared_task(
    name="apps.checkout.tasks.process_checkout_saga",
    acks_late=True,
    reject_on_worker_lost=True,
    autoretry_for=_RETRYABLE_DB_ERRORS,
    retry_backoff=True,
    retry_kwargs={"max_retries": 8},
)
def process_checkout_saga(saga_id, payload=None):
    payload = payload or {}
    claim = claim_checkout_saga(saga_id, claim_token=payload.get("claim_token"))
    if claim is None:
        current = CheckoutSaga.objects.filter(pk=saga_id).values_list("state", flat=True).first()
        return current or "MISSING"

    owner = claim["owner"]
    state = claim["state"]
    if state in {CheckoutSaga.State.PAYMENT_PENDING, CheckoutSaga.State.PAYMENT_UNKNOWN}:
        provider = get_payment_provider()
        try:
            if state == CheckoutSaga.State.PAYMENT_UNKNOWN:
                result = provider.lookup(
                    provider_reference=claim["provider_reference"],
                    idempotency_key=claim["provider_idempotency_key"],
                )
                if result is None:
                    result = provider.initiate(
                        idempotency_key=claim["provider_idempotency_key"],
                        amount=claim["amount"],
                        currency=claim["currency"],
                    )
            else:
                result = provider.initiate(
                    idempotency_key=claim["provider_idempotency_key"],
                    amount=claim["amount"],
                    currency=claim["currency"],
                )
        except ProviderTimeout as exc:
            return note_provider_unknown(
                saga_id,
                owner,
                provider_reference=exc.provider_reference,
                error_code="PROVIDER_TIMEOUT",
            )
        state = apply_provider_result(saga_id, owner, result)

    if state == CheckoutSaga.State.INVENTORY_CONFIRM_PENDING:
        return complete_successful_checkout(saga_id, owner).state
    if state == CheckoutSaga.State.COMPENSATION_PENDING:
        return compensate_declined_checkout(saga_id, owner).state
    return state


@shared_task(
    name="apps.checkout.tasks.recover_checkout_sagas",
    acks_late=True,
    reject_on_worker_lost=True,
    autoretry_for=_RETRYABLE_DB_ERRORS,
    retry_backoff=True,
    retry_kwargs={"max_retries": 8},
)
def recover_checkout_sagas(batch_size=100, lease_seconds=60):
    return recover_stale_checkout_sagas(batch_size=batch_size, lease_seconds=lease_seconds)
