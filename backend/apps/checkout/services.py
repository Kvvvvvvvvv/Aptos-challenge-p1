"""Transactional checkout saga transitions and recovery primitives."""
from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.db.models.functions import Now

from apps.checkout.models import CheckoutEvent, CheckoutSaga
from apps.idempotency.models import OutboxEvent
from apps.inventory.services import InvalidReservationState, confirm_sale, release_stock
from apps.orders.models import CustomerOrder, OrderItem
from apps.payments.models import Payment
from apps.payments.providers import ProviderResult
from apps.reservations.models import Reservation, ReservationItemAllocation


class InvalidSagaTransition(Exception):
    """Raised when a saga state transition is not in the state machine."""


class SagaLeaseLost(Exception):
    """Raised when a worker attempts a write after its lease was replaced."""


ALLOWED_TRANSITIONS = {
    CheckoutSaga.State.STARTED: {CheckoutSaga.State.PAYMENT_PENDING},
    CheckoutSaga.State.PAYMENT_PENDING: {
        CheckoutSaga.State.PAYMENT_UNKNOWN,
        CheckoutSaga.State.PAYMENT_SUCCEEDED,
        CheckoutSaga.State.PAYMENT_FAILED,
    },
    CheckoutSaga.State.PAYMENT_UNKNOWN: {
        CheckoutSaga.State.PAYMENT_SUCCEEDED,
        CheckoutSaga.State.PAYMENT_FAILED,
        CheckoutSaga.State.MANUAL_REVIEW,
    },
    CheckoutSaga.State.PAYMENT_SUCCEEDED: {CheckoutSaga.State.INVENTORY_CONFIRM_PENDING},
    CheckoutSaga.State.INVENTORY_CONFIRM_PENDING: {
        CheckoutSaga.State.COMPLETED,
        CheckoutSaga.State.MANUAL_REVIEW,
    },
    CheckoutSaga.State.PAYMENT_FAILED: {CheckoutSaga.State.COMPENSATION_PENDING},
    CheckoutSaga.State.COMPENSATION_PENDING: {
        CheckoutSaga.State.COMPENSATED,
        CheckoutSaga.State.MANUAL_REVIEW,
    },
    CheckoutSaga.State.MANUAL_REVIEW: set(),
    CheckoutSaga.State.COMPLETED: set(),
    CheckoutSaga.State.COMPENSATED: set(),
}


def record_checkout_event(saga, event_type, *, metadata=None, operation_ref=None):
    return CheckoutEvent.objects.create(
        saga=saga,
        event_type=event_type,
        operation_ref=operation_ref or uuid4(),
        metadata=metadata or {},
    )


def transition_saga(saga, new_state, *, event_type=None, metadata=None):
    if saga.state == new_state:
        return False
    if new_state not in ALLOWED_TRANSITIONS.get(saga.state, set()):
        raise InvalidSagaTransition(f"Cannot move checkout saga from {saga.state} to {new_state}.")
    saga.state = new_state
    saga.save(update_fields=["state", "updated_at"])
    if event_type:
        record_checkout_event(saga, event_type, metadata=metadata)
    return True


def enqueue_saga(saga, *, available_at=None, payload=None):
    return OutboxEvent.objects.create(
        task_name="apps.checkout.tasks.process_checkout_saga",
        aggregate_type="checkout_saga",
        aggregate_id=saga.pk,
        payload=payload or {},
        available_at=available_at or Now(),
    )


@transaction.atomic
def claim_checkout_saga(saga_id, *, claim_token=None, lease_seconds=60):
    saga = CheckoutSaga.objects.select_for_update().filter(pk=saga_id).first()
    if saga is None or saga.state in {CheckoutSaga.State.COMPLETED, CheckoutSaga.State.COMPENSATED,
                                     CheckoutSaga.State.MANUAL_REVIEW}:
        return None
    db_now = CheckoutSaga.objects.filter(pk=saga.pk).annotate(db_now=Now()).values_list(
        "db_now", flat=True
    ).get()
    if saga.next_retry_at is not None and saga.next_retry_at > db_now:
        return None
    if claim_token is not None:
        if saga.lease_owner != str(claim_token) or saga.lease_until is None or saga.lease_until <= db_now:
            return None
    elif saga.lease_until is not None and saga.lease_until > db_now:
        return None

    owner = uuid4().hex
    saga.lease_owner = owner
    saga.lease_until = db_now + timedelta(seconds=lease_seconds)
    saga.next_retry_at = None
    saga.save(update_fields=["lease_owner", "lease_until", "next_retry_at", "updated_at"])
    if saga.state == CheckoutSaga.State.STARTED:
        transition_saga(
            saga,
            CheckoutSaga.State.PAYMENT_PENDING,
            event_type=CheckoutEvent.EventType.PAYMENT_REQUESTED,
        )
    elif saga.state == CheckoutSaga.State.PAYMENT_SUCCEEDED:
        transition_saga(saga, CheckoutSaga.State.INVENTORY_CONFIRM_PENDING)
    elif saga.state == CheckoutSaga.State.PAYMENT_FAILED:
        transition_saga(
            saga,
            CheckoutSaga.State.COMPENSATION_PENDING,
            event_type=CheckoutEvent.EventType.COMPENSATION_REQUESTED,
        )
    payment = Payment.objects.get(saga=saga)
    return {
        "owner": owner,
        "state": saga.state,
        "payment_id": payment.pk,
        "provider_idempotency_key": payment.provider_idempotency_key,
        "provider_reference": payment.provider_reference,
        "amount": str(payment.amount),
        "currency": payment.currency,
        "payment_status": payment.status,
    }


def _lock_owned_saga(saga_id, owner):
    saga = CheckoutSaga.objects.select_for_update().get(pk=saga_id)
    if saga.state in {
        CheckoutSaga.State.COMPLETED,
        CheckoutSaga.State.COMPENSATED,
        CheckoutSaga.State.MANUAL_REVIEW,
    }:
        return saga
    db_now = CheckoutSaga.objects.filter(pk=saga.pk).annotate(db_now=Now()).values_list(
        "db_now", flat=True
    ).get()
    if saga.lease_owner != owner or saga.lease_until is None or saga.lease_until <= db_now:
        raise SagaLeaseLost("The checkout saga lease was claimed by another worker.")
    return saga


@transaction.atomic
def note_provider_unknown(saga_id, owner, *, provider_reference=None, response=None, error_code="PAYMENT_TIMEOUT"):
    saga = _lock_owned_saga(saga_id, owner)
    if saga.state not in {CheckoutSaga.State.PAYMENT_PENDING, CheckoutSaga.State.PAYMENT_UNKNOWN}:
        return saga.state
    payment = Payment.objects.select_for_update().get(saga=saga)
    payment.status = Payment.Status.UNKNOWN
    payment.provider_reference = provider_reference or payment.provider_reference
    payment.provider_response = response or {"outcome": "unknown"}
    payment.failure_reason = None
    payment.save(update_fields=["status", "provider_reference", "provider_response", "failure_reason", "updated_at"])

    if saga.state == CheckoutSaga.State.PAYMENT_PENDING:
        transition_saga(
            saga,
            CheckoutSaga.State.PAYMENT_UNKNOWN,
            event_type=CheckoutEvent.EventType.PAYMENT_UNKNOWN,
            metadata={"reason": error_code},
        )
    else:
        record_checkout_event(
            saga,
            CheckoutEvent.EventType.PAYMENT_UNKNOWN,
            metadata={"reason": error_code, "retry": saga.retry_count + 1},
        )
    saga.retry_count += 1
    saga.last_error_code = error_code
    now = CheckoutSaga.objects.filter(pk=saga.pk).annotate(db_now=Now()).values_list(
        "db_now", flat=True
    ).get()
    retry_limit = int(getattr(settings, "CHECKOUT_RECONCILIATION_MAX_RETRIES", 6))
    if saga.retry_count >= retry_limit:
        transition_saga(
            saga,
            CheckoutSaga.State.MANUAL_REVIEW,
            event_type=CheckoutEvent.EventType.MANUAL_REVIEW,
            metadata={"reason": error_code, "retry_count": saga.retry_count},
        )
        saga.next_retry_at = None
    else:
        base_delay = int(getattr(settings, "CHECKOUT_RECONCILIATION_BASE_DELAY_SECONDS", 5))
        delay = min(300, base_delay * (2 ** max(0, saga.retry_count - 1)))
        saga.next_retry_at = now + timedelta(seconds=delay)
        enqueue_saga(saga, available_at=saga.next_retry_at)
    saga.lease_owner = None
    saga.lease_until = None
    saga.save(update_fields=[
        "retry_count", "last_error_code", "next_retry_at", "lease_owner", "lease_until", "updated_at"
    ])
    return saga.state


@transaction.atomic
def apply_provider_result(saga_id, owner, result: ProviderResult):
    saga = _lock_owned_saga(saga_id, owner)
    if saga.state not in {CheckoutSaga.State.PAYMENT_PENDING, CheckoutSaga.State.PAYMENT_UNKNOWN}:
        return saga.state
    payment = Payment.objects.select_for_update().get(saga=saga)
    payment.provider_reference = result.provider_reference or payment.provider_reference
    payment.provider_response = result.response
    if result.status == Payment.Status.UNKNOWN:
        # Persist the provider's reference before entering the retry path.
        payment.status = Payment.Status.UNKNOWN
        payment.save(update_fields=["status", "provider_reference", "provider_response", "updated_at"])
        return note_provider_unknown(
            saga_id,
            owner,
            provider_reference=payment.provider_reference,
            response=result.response,
            error_code="PROVIDER_STATUS_UNKNOWN",
        )
    if result.status == Payment.Status.SUCCEEDED:
        payment.status = Payment.Status.SUCCEEDED
        payment.failure_reason = None
        payment.save(update_fields=["status", "provider_reference", "provider_response", "failure_reason", "updated_at"])
        transition_saga(
            saga,
            CheckoutSaga.State.PAYMENT_SUCCEEDED,
            event_type=CheckoutEvent.EventType.PAYMENT_SUCCEEDED,
        )
        transition_saga(saga, CheckoutSaga.State.INVENTORY_CONFIRM_PENDING)
    elif result.status == Payment.Status.DECLINED:
        payment.status = Payment.Status.DECLINED
        payment.failure_reason = result.failure_reason or "PAYMENT_DECLINED"
        payment.save(update_fields=["status", "provider_reference", "provider_response", "failure_reason", "updated_at"])
        transition_saga(
            saga,
            CheckoutSaga.State.PAYMENT_FAILED,
            event_type=CheckoutEvent.EventType.PAYMENT_DECLINED,
            metadata={"reason": payment.failure_reason},
        )
        transition_saga(
            saga,
            CheckoutSaga.State.COMPENSATION_PENDING,
            event_type=CheckoutEvent.EventType.COMPENSATION_REQUESTED,
        )
    else:
        raise ValueError(f"Unsupported provider status {result.status!r}.")
    saga.last_error_code = None
    saga.save(update_fields=["last_error_code", "updated_at"])
    return saga.state


@transaction.atomic
def complete_successful_checkout(saga_id, owner):
    saga = _lock_owned_saga(saga_id, owner)
    if saga.state == CheckoutSaga.State.COMPLETED:
        return saga
    if saga.state != CheckoutSaga.State.INVENTORY_CONFIRM_PENDING:
        raise InvalidSagaTransition("Only a paid checkout can confirm inventory and create an order.")
    payment = Payment.objects.select_for_update().get(saga=saga)
    if payment.status != Payment.Status.SUCCEEDED:
        raise InvalidSagaTransition("A confirmed payment is required to create an order.")
    reservation = Reservation.objects.select_for_update().get(pk=saga.reservation_id)
    if reservation.status == Reservation.Status.CHECKOUT_PENDING:
        confirm_sale(reservation.pk)
    elif reservation.status != Reservation.Status.CONFIRMED:
        raise InvalidReservationState(f"Cannot confirm checkout with reservation state {reservation.status}.")

    order = CustomerOrder.objects.filter(saga=saga).first()
    if order is None:
        order = CustomerOrder.objects.create(
            saga=saga,
            reservation=reservation,
            customer_id=reservation.customer_id or "",
            status=CustomerOrder.Status.CONFIRMED,
            total_amount=payment.amount,
            currency=payment.currency,
        )
        allocations = list(
            ReservationItemAllocation.objects.filter(reservation_item__reservation=reservation)
            .select_related("reservation_item__sku", "inventory__fulfilment_node")
            .order_by("reservation_item_id", "inventory__fulfilment_node_id", "inventory_id")
        )
        if not allocations:
            raise InvalidSagaTransition("A checkout reservation has no inventory allocations.")
        OrderItem.objects.bulk_create([
            OrderItem(
                order=order,
                sku=allocation.reservation_item.sku,
                fulfilment_node=allocation.inventory.fulfilment_node,
                quantity=allocation.allocated_quantity,
                unit_price=Decimal(allocation.reservation_item.unit_price_minor) / Decimal("100"),
                currency=allocation.reservation_item.currency,
            )
            for allocation in allocations
        ])
    record_checkout_event(
        saga,
        CheckoutEvent.EventType.INVENTORY_CONFIRMED,
        metadata={"order_id": str(order.pk)},
    )
    transition_saga(
        saga,
        CheckoutSaga.State.COMPLETED,
        event_type=CheckoutEvent.EventType.CHECKOUT_COMPLETED,
        metadata={"order_id": str(order.pk)},
    )
    saga.completed_at = CheckoutSaga.objects.filter(pk=saga.pk).annotate(db_now=Now()).values_list(
        "db_now", flat=True
    ).get()
    saga.lease_owner = None
    saga.lease_until = None
    saga.save(update_fields=["completed_at", "lease_owner", "lease_until", "updated_at"])
    return saga


@transaction.atomic
def compensate_declined_checkout(saga_id, owner):
    saga = _lock_owned_saga(saga_id, owner)
    if saga.state == CheckoutSaga.State.COMPENSATED:
        return saga
    if saga.state != CheckoutSaga.State.COMPENSATION_PENDING:
        raise InvalidSagaTransition("Only a confirmed decline can compensate checkout inventory.")
    payment = Payment.objects.select_for_update().get(saga=saga)
    if payment.status != Payment.Status.DECLINED:
        raise InvalidSagaTransition("Unknown or successful payments cannot release checkout inventory.")
    reservation = Reservation.objects.select_for_update().get(pk=saga.reservation_id)
    if reservation.status == Reservation.Status.CHECKOUT_PENDING:
        release_stock(reservation.pk, terminal_status=Reservation.Status.COMPENSATED)
    elif reservation.status != Reservation.Status.COMPENSATED:
        raise InvalidReservationState(f"Cannot compensate reservation state {reservation.status}.")
    Reservation.objects.filter(pk=reservation.pk).update(failure_code=payment.failure_reason)
    transition_saga(
        saga,
        CheckoutSaga.State.COMPENSATED,
        event_type=CheckoutEvent.EventType.COMPENSATED,
        metadata={"reason": payment.failure_reason},
    )
    saga.completed_at = CheckoutSaga.objects.filter(pk=saga.pk).annotate(db_now=Now()).values_list(
        "db_now", flat=True
    ).get()
    saga.lease_owner = None
    saga.lease_until = None
    saga.save(update_fields=["completed_at", "lease_owner", "lease_until", "updated_at"])
    return saga


@transaction.atomic
def recover_stale_checkout_sagas(batch_size=100, lease_seconds=60):
    now = CheckoutSaga.objects.annotate(db_now=Now()).values_list("db_now", flat=True).first()
    candidates = list(
        CheckoutSaga.objects.select_for_update(skip_locked=True)
        .filter(state__in=[
            CheckoutSaga.State.STARTED,
            CheckoutSaga.State.PAYMENT_PENDING,
            CheckoutSaga.State.PAYMENT_UNKNOWN,
            CheckoutSaga.State.PAYMENT_SUCCEEDED,
            CheckoutSaga.State.INVENTORY_CONFIRM_PENDING,
            CheckoutSaga.State.PAYMENT_FAILED,
            CheckoutSaga.State.COMPENSATION_PENDING,
        ])
        .filter(Q(lease_until__isnull=True) | Q(lease_until__lte=Now()))
        .filter(Q(next_retry_at__isnull=True) | Q(next_retry_at__lte=Now()))
        .order_by("created_at", "pk")[:batch_size]
    )
    for saga in candidates:
        claim_token = uuid4().hex
        saga.lease_owner = claim_token
        saga.lease_until = now + timedelta(seconds=lease_seconds)
        saga.save(update_fields=["lease_owner", "lease_until", "updated_at"])
        enqueue_saga(saga, payload={"claim_token": claim_token})
    return len(candidates)
