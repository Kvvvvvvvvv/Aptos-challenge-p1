from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from apps.checkout import services as checkout_services
from apps.checkout import tasks as checkout_tasks
from apps.checkout.models import CheckoutEvent, CheckoutSaga
from apps.checkout.services import (
    claim_checkout_saga,
    compensate_declined_checkout,
    recover_stale_checkout_sagas,
)
from apps.checkout.tasks import process_checkout_saga
from apps.idempotency.models import IdempotencyRecord, OutboxEvent
from apps.inventory.models import FulfilmentNode, Inventory, InventoryMovement, SKU
from apps.inventory.services import reserve_stock
from apps.orders.models import CustomerOrder, OrderItem
from apps.payments.models import MockProviderTransaction, Payment
from apps.payments.providers import MockPaymentProvider, ProviderResult, ProviderTimeout
from apps.reservations.models import Reservation, ReservationItem
from apps.reservations.tasks import expire_due_reservations


pytestmark = pytest.mark.django_db


@pytest.fixture
def active_reservation():
    customer_id = "checkout-customer"
    node = FulfilmentNode.objects.create(code="CHECKOUT-WH", name="Checkout warehouse", node_type="WAREHOUSE")
    sku = SKU.objects.create(
        sku_code="CHECKOUT-SKU", name="Checkout item", unit_price_minor=1250, currency="USD"
    )
    inventory = Inventory.objects.create(
        fulfilment_node=node, sku=sku, initial_qty=10, available_qty=10
    )
    idem = IdempotencyRecord.objects.create(
        client_id=customer_id,
        idempotency_key=uuid4().hex,
        method="POST",
        request_path="/api/reservations/",
        request_hash=uuid4().hex * 2,
        response_status=202,
        response_body={"status": "ACTIVE"},
        expires_at=timezone.now() + timedelta(days=1),
    )
    reservation = Reservation.objects.create(customer_id=customer_id, idempotency_record=idem)
    ReservationItem.objects.create(
        reservation=reservation,
        sku=sku,
        requested_quantity=2,
        unit_price_minor=1250,
        currency="USD",
    )
    reserve_stock(reservation)
    inventory.refresh_from_db()
    reservation.refresh_from_db()
    return reservation, inventory


class QueueProvider:
    def __init__(self, initiate_results=(), lookup_results=()):
        self.initiate_results = list(initiate_results)
        self.lookup_results = list(lookup_results)
        self.initiate_keys = []
        self.lookup_keys = []

    def initiate(self, *, idempotency_key, amount, currency):
        self.initiate_keys.append((idempotency_key, amount, currency))
        result = self.initiate_results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    def lookup(self, *, provider_reference, idempotency_key):
        self.lookup_keys.append((provider_reference, idempotency_key))
        return self.lookup_results.pop(0)


def _start_checkout(reservation, *, key="checkout-key", client_id="checkout-customer"):
    return APIClient().post(
        "/api/checkout/",
        {"reservation_id": str(reservation.pk)},
        format="json",
        HTTP_IDEMPOTENCY_KEY=key,
        HTTP_X_CLIENT_ID=client_id,
    )


def _run_saga(saga):
    return process_checkout_saga.apply(args=[str(saga.pk)], throw=True).get()


def _recover_and_run(saga):
    CheckoutSaga.objects.filter(pk=saga.pk).update(
        lease_until=timezone.now() - timedelta(seconds=1)
    )
    assert recover_stale_checkout_sagas() == 1
    recovery_event = next(
        event for event in OutboxEvent.objects.filter(aggregate_id=saga.pk)
        if "claim_token" in event.payload
    )
    return process_checkout_saga.apply(
        args=[str(saga.pk), {"claim_token": recovery_event.payload["claim_token"]}],
        throw=True,
    ).get()


def _success_result(reference="mock-success-1"):
    return ProviderResult(
        Payment.Status.SUCCEEDED,
        reference,
        {"provider": "test", "status": "SUCCEEDED"},
    )


def _decline_result(reference="mock-decline-1"):
    return ProviderResult(
        Payment.Status.DECLINED,
        reference,
        {"provider": "test", "status": "DECLINED"},
        "CARD_DECLINED",
    )


def _unknown_result(reference="mock-unknown-1"):
    return ProviderResult(
        Payment.Status.UNKNOWN,
        reference,
        {"provider": "test", "status": "UNKNOWN"},
    )


def test_checkout_success_confirms_stock_and_creates_one_order(active_reservation, monkeypatch):
    reservation, inventory = active_reservation
    response = _start_checkout(reservation)
    assert response.status_code == 202
    assert response.data["status"] == CheckoutSaga.State.STARTED
    replay = _start_checkout(reservation)
    assert replay.status_code == 202 and replay.data == response.data

    saga = CheckoutSaga.objects.get(pk=response.data["checkout_id"])
    payment = Payment.objects.get(saga=saga)
    assert payment.amount == Decimal("25.00")
    assert payment.currency == "USD"
    pending_detail = APIClient().get(
        f"/api/checkout/{saga.pk}/", HTTP_X_CLIENT_ID="checkout-customer"
    )
    assert pending_detail.status_code == 200
    assert pending_detail.data["payment_status"] == Payment.Status.PENDING
    assert pending_detail.data["order_id"] is None
    reservation.refresh_from_db()
    assert reservation.status == Reservation.Status.CHECKOUT_PENDING

    provider = QueueProvider([_success_result()])
    monkeypatch.setattr("apps.checkout.tasks.get_payment_provider", lambda: provider)
    assert _run_saga(saga) == CheckoutSaga.State.COMPLETED

    saga.refresh_from_db()
    payment.refresh_from_db()
    reservation.refresh_from_db()
    inventory.refresh_from_db()
    order = CustomerOrder.objects.get(saga=saga)
    explanation = APIClient().get(
        f"/api/orders/{order.pk}/allocation-explanation/",
        HTTP_X_CLIENT_ID="checkout-customer",
    )
    assert explanation.status_code == 200
    assert explanation.data["shipment_count"] == 1
    assert explanation.data["distance_metric"] == "unavailable"
    assert APIClient().get(
        f"/api/orders/{order.pk}/allocation-explanation/", HTTP_X_CLIENT_ID="somebody-else"
    ).status_code == 404
    assert saga.state == CheckoutSaga.State.COMPLETED
    assert payment.status == Payment.Status.SUCCEEDED
    assert reservation.status == Reservation.Status.CONFIRMED
    assert (inventory.sold_qty, inventory.reserved_qty, inventory.available_qty) == (2, 0, 8)
    assert order.total_amount == Decimal("25.00")
    assert order.items.get().quantity == 2
    assert OrderItem.objects.filter(order=order).count() == 1
    assert inventory.movements.filter(movement_type=InventoryMovement.MovementType.SALE).count() == 1
    assert saga.events.filter(event_type=CheckoutEvent.EventType.CHECKOUT_COMPLETED).count() == 1
    assert _run_saga(saga) == CheckoutSaga.State.COMPLETED
    assert CustomerOrder.objects.filter(saga=saga).count() == 1
    assert Payment.objects.filter(saga=saga).count() == 1
    assert provider.initiate_keys == [(payment.provider_idempotency_key, "25.00", "USD")]
    assert inventory.movements.filter(movement_type=InventoryMovement.MovementType.SALE).count() == 1
    assert inventory.sold_qty + inventory.reserved_qty + inventory.available_qty == inventory.initial_qty


def test_declined_payment_compensates_once_and_creates_no_order(active_reservation, monkeypatch):
    reservation, inventory = active_reservation
    response = _start_checkout(reservation)
    saga = CheckoutSaga.objects.get(pk=response.data["checkout_id"])
    provider = QueueProvider([_decline_result()])
    monkeypatch.setattr("apps.checkout.tasks.get_payment_provider", lambda: provider)

    assert _run_saga(saga) == CheckoutSaga.State.COMPENSATED
    assert compensate_declined_checkout(saga.pk, "already-finished").state == CheckoutSaga.State.COMPENSATED
    saga.refresh_from_db()
    reservation.refresh_from_db()
    inventory.refresh_from_db()
    assert saga.state == CheckoutSaga.State.COMPENSATED
    assert reservation.status == Reservation.Status.COMPENSATED
    assert (inventory.available_qty, inventory.reserved_qty, inventory.sold_qty) == (10, 0, 0)
    assert inventory.movements.filter(movement_type=InventoryMovement.MovementType.RELEASE).count() == 1
    assert inventory.movements.filter(operation_key__isnull=False).count() == 2
    assert not CustomerOrder.objects.filter(saga=saga).exists()
    assert Payment.objects.filter(saga=saga).count() == 1
    assert inventory.sold_qty + inventory.reserved_qty + inventory.available_qty == inventory.initial_qty


def test_checkout_idempotency_key_cannot_be_reused_for_another_reservation(active_reservation):
    reservation, inventory = active_reservation
    first = _start_checkout(reservation, key="checkout-payload-conflict")
    second_idem = IdempotencyRecord.objects.create(
        client_id="checkout-customer",
        idempotency_key=uuid4().hex,
        method="POST",
        request_path="/api/reservations/",
        request_hash=uuid4().hex * 2,
        expires_at=timezone.now() + timedelta(days=1),
    )
    second_reservation = Reservation.objects.create(
        customer_id="checkout-customer", idempotency_record=second_idem
    )
    ReservationItem.objects.create(
        reservation=second_reservation,
        sku=reservation.items.get().sku,
        requested_quantity=1,
        unit_price_minor=1250,
        currency="USD",
    )
    reserve_stock(second_reservation)

    conflict = _start_checkout(second_reservation, key="checkout-payload-conflict")

    assert first.status_code == 202
    assert conflict.status_code == 409
    assert conflict.data["error"]["code"] == "KEY_REUSED_WITH_DIFFERENT_REQUEST"
    assert CheckoutSaga.objects.count() == 1
    assert Payment.objects.count() == 1
    inventory.refresh_from_db()
    assert inventory.sold_qty + inventory.reserved_qty + inventory.available_qty == inventory.initial_qty


def test_unknown_payment_keeps_inventory_held_until_reconciled(active_reservation, monkeypatch):
    reservation, inventory = active_reservation
    response = _start_checkout(reservation)
    saga = CheckoutSaga.objects.get(pk=response.data["checkout_id"])
    provider = QueueProvider([_unknown_result()], [_success_result("mock-unknown-1")])
    monkeypatch.setattr("apps.checkout.tasks.get_payment_provider", lambda: provider)

    assert _run_saga(saga) == CheckoutSaga.State.PAYMENT_UNKNOWN
    saga.refresh_from_db()
    inventory.refresh_from_db()
    reservation.refresh_from_db()
    assert saga.state == CheckoutSaga.State.PAYMENT_UNKNOWN
    assert reservation.status == Reservation.Status.CHECKOUT_PENDING
    assert (inventory.reserved_qty, inventory.available_qty, inventory.sold_qty) == (2, 8, 0)
    assert not CustomerOrder.objects.filter(saga=saga).exists()

    held_at = timezone.now() - timedelta(minutes=6)
    Reservation.objects.filter(pk=reservation.pk).update(
        held_at=held_at, expires_at=held_at + timedelta(minutes=5)
    )
    assert expire_due_reservations() == 0
    inventory.refresh_from_db()
    assert inventory.reserved_qty == 2

    CheckoutSaga.objects.filter(pk=saga.pk).update(next_retry_at=timezone.now() - timedelta(seconds=1))
    assert _run_saga(saga) == CheckoutSaga.State.COMPLETED
    inventory.refresh_from_db()
    assert inventory.sold_qty == 2 and inventory.reserved_qty == 0


def test_timeout_before_provider_processing_retries_same_payment_key(active_reservation, monkeypatch):
    reservation, _ = active_reservation
    response = _start_checkout(reservation)
    saga = CheckoutSaga.objects.get(pk=response.data["checkout_id"])
    provider = QueueProvider(
        [ProviderTimeout("request did not reach provider"), _success_result("mock-after-retry")],
        [None],
    )
    monkeypatch.setattr("apps.checkout.tasks.get_payment_provider", lambda: provider)
    assert _run_saga(saga) == CheckoutSaga.State.PAYMENT_UNKNOWN
    CheckoutSaga.objects.filter(pk=saga.pk).update(next_retry_at=timezone.now() - timedelta(seconds=1))
    assert _run_saga(saga) == CheckoutSaga.State.COMPLETED
    assert provider.initiate_keys[0][0] == provider.initiate_keys[1][0]
    assert len(provider.initiate_keys) == 2


def test_lost_success_response_reconciles_without_second_charge(active_reservation, monkeypatch):
    reservation, inventory = active_reservation
    response = _start_checkout(reservation)
    saga = CheckoutSaga.objects.get(pk=response.data["checkout_id"])
    provider = QueueProvider(
        [ProviderTimeout("response lost", provider_reference="mock-lost-success")],
        [_success_result("mock-lost-success")],
    )
    monkeypatch.setattr("apps.checkout.tasks.get_payment_provider", lambda: provider)
    assert _run_saga(saga) == CheckoutSaga.State.PAYMENT_UNKNOWN
    CheckoutSaga.objects.filter(pk=saga.pk).update(next_retry_at=timezone.now() - timedelta(seconds=1))
    assert _run_saga(saga) == CheckoutSaga.State.COMPLETED
    assert provider.initiate_keys == [(f"checkout:{saga.pk}", "25.00", "USD")]
    assert len(provider.lookup_keys) == 1
    inventory.refresh_from_db()
    assert inventory.sold_qty == 2 and inventory.reserved_qty == 0


@override_settings(CHECKOUT_RECONCILIATION_MAX_RETRIES=2)
def test_unknown_reconciliation_threshold_moves_to_manual_review(active_reservation, monkeypatch):
    reservation, inventory = active_reservation
    response = _start_checkout(reservation)
    saga = CheckoutSaga.objects.get(pk=response.data["checkout_id"])
    provider = QueueProvider([_unknown_result()], [_unknown_result(), _unknown_result()])
    monkeypatch.setattr("apps.checkout.tasks.get_payment_provider", lambda: provider)

    assert _run_saga(saga) == CheckoutSaga.State.PAYMENT_UNKNOWN
    CheckoutSaga.objects.filter(pk=saga.pk).update(next_retry_at=timezone.now() - timedelta(seconds=1))
    assert _run_saga(saga) == CheckoutSaga.State.MANUAL_REVIEW
    reservation.refresh_from_db()
    inventory.refresh_from_db()
    assert reservation.status == Reservation.Status.CHECKOUT_PENDING
    assert inventory.reserved_qty == 2
    assert not CustomerOrder.objects.filter(saga=saga).exists()


def test_checkout_is_single_use_and_requires_matching_client(active_reservation):
    reservation, _ = active_reservation
    client = APIClient()
    denied = client.post(
        "/api/checkout/", {"reservation_id": str(reservation.pk)}, format="json",
        HTTP_IDEMPOTENCY_KEY="denied-checkout", HTTP_X_CLIENT_ID="someone-else",
    )
    assert denied.status_code == 403
    allowed = _start_checkout(reservation, key="first-checkout")
    second_key = _start_checkout(reservation, key="different-checkout-key")
    assert allowed.status_code == 202
    assert second_key.status_code == 409
    assert CheckoutSaga.objects.filter(reservation=reservation).count() == 1


def test_checkout_requires_idempotency_key_and_rejects_expired_hold(active_reservation):
    reservation, _ = active_reservation
    client = APIClient()
    no_key = client.post(
        "/api/checkout/", {"reservation_id": str(reservation.pk)}, format="json",
        HTTP_X_CLIENT_ID="checkout-customer",
    )
    assert no_key.status_code == 400

    held_at = timezone.now() - timedelta(minutes=6)
    Reservation.objects.filter(pk=reservation.pk).update(
        held_at=held_at, expires_at=held_at + timedelta(minutes=5)
    )
    expired = _start_checkout(reservation, key="expired-checkout")
    assert expired.status_code == 410
    assert not CheckoutSaga.objects.filter(reservation=reservation).exists()


def test_checkout_status_endpoint_returns_payment_and_order_state(active_reservation, monkeypatch):
    reservation, _ = active_reservation
    response = _start_checkout(reservation)
    saga = CheckoutSaga.objects.get(pk=response.data["checkout_id"])
    monkeypatch.setattr(
        "apps.checkout.tasks.get_payment_provider",
        lambda: QueueProvider([_success_result()]),
    )
    _run_saga(saga)
    detail = APIClient().get(
        f"/api/checkout/{saga.pk}/", HTTP_X_CLIENT_ID="checkout-customer"
    )
    assert detail.status_code == 200
    assert detail.data["status"] == CheckoutSaga.State.COMPLETED
    assert detail.data["payment_status"] == Payment.Status.SUCCEEDED
    assert detail.data["order_id"] == str(CustomerOrder.objects.get(saga=saga).pk)
    assert detail.data["failure_reason"] is None


def test_mock_provider_idempotency_and_outcome_distribution(active_reservation, monkeypatch):
    monkeypatch.setattr("apps.payments.providers.secrets.randbelow", lambda bound: 0)
    provider = MockPaymentProvider()
    success = provider.initiate(idempotency_key="provider-success", amount="1.00", currency="USD")
    same = provider.initiate(idempotency_key="provider-success", amount="1.00", currency="USD")
    assert success.status == same.status == Payment.Status.SUCCEEDED
    assert success.provider_reference == same.provider_reference

    monkeypatch.setattr("apps.payments.providers.secrets.randbelow", lambda bound: 80)
    declined = provider.initiate(idempotency_key="provider-decline", amount="1.00", currency="USD")
    assert declined.status == Payment.Status.DECLINED

    values = iter([95, 1])
    monkeypatch.setattr("apps.payments.providers.secrets.randbelow", lambda bound: next(values))
    unknown = provider.initiate(idempotency_key="provider-unknown", amount="1.00", currency="USD")
    assert unknown.status == Payment.Status.UNKNOWN
    assert provider.lookup(
        provider_reference=unknown.provider_reference, idempotency_key="provider-unknown"
    ).status == Payment.Status.UNKNOWN
    assert provider.lookup(
        provider_reference=unknown.provider_reference, idempotency_key="provider-unknown"
    ).status == Payment.Status.DECLINED
    assert MockProviderTransaction.objects.filter(provider_idempotency_key="provider-success").count() == 1


def test_recovery_lease_token_is_consumed_by_only_one_worker(active_reservation):
    reservation, _ = active_reservation
    response = _start_checkout(reservation)
    saga = CheckoutSaga.objects.get(pk=response.data["checkout_id"])
    assert recover_stale_checkout_sagas() == 1
    event = next(
        event for event in OutboxEvent.objects.filter(aggregate_id=saga.pk)
        if "claim_token" in event.payload
    )
    token = event.payload["claim_token"]
    claim = claim_checkout_saga(saga.pk, claim_token=token)
    assert claim is not None
    assert claim_checkout_saga(saga.pk, claim_token=token) is None
    assert CheckoutSaga.objects.filter(pk=saga.pk).first().lease_owner == claim["owner"]


def test_crash_before_provider_call_is_recovered(active_reservation, monkeypatch):
    reservation, _ = active_reservation
    response = _start_checkout(reservation)
    saga = CheckoutSaga.objects.get(pk=response.data["checkout_id"])
    claim = claim_checkout_saga(saga.pk)
    assert claim["state"] == CheckoutSaga.State.PAYMENT_PENDING
    provider = QueueProvider([_success_result()])
    monkeypatch.setattr("apps.checkout.tasks.get_payment_provider", lambda: provider)

    assert _recover_and_run(saga) == CheckoutSaga.State.COMPLETED
    assert len(provider.initiate_keys) == 1


def test_crash_after_provider_success_before_db_update_reuses_provider_result(
    active_reservation, monkeypatch
):
    reservation, _ = active_reservation
    response = _start_checkout(reservation)
    saga = CheckoutSaga.objects.get(pk=response.data["checkout_id"])
    monkeypatch.setattr("apps.payments.providers.secrets.randbelow", lambda bound: 0)
    provider = MockPaymentProvider()
    monkeypatch.setattr(checkout_tasks, "get_payment_provider", lambda: provider)
    actual_apply = checkout_tasks.apply_provider_result

    def crash_after_provider(*args, **kwargs):
        raise RuntimeError("simulated worker crash after provider success")

    monkeypatch.setattr(checkout_tasks, "apply_provider_result", crash_after_provider)
    with pytest.raises(RuntimeError):
        _run_saga(saga)
    payment = Payment.objects.get(saga=saga)
    assert MockProviderTransaction.objects.get(
        provider_idempotency_key=payment.provider_idempotency_key
    ).status == MockProviderTransaction.Status.SUCCEEDED
    monkeypatch.setattr(checkout_tasks, "apply_provider_result", actual_apply)

    assert _recover_and_run(saga) == CheckoutSaga.State.COMPLETED
    assert MockProviderTransaction.objects.filter(
        provider_idempotency_key=payment.provider_idempotency_key
    ).count() == 1


def test_crash_during_inventory_confirmation_rolls_back_then_recovers(active_reservation, monkeypatch):
    reservation, inventory = active_reservation
    response = _start_checkout(reservation)
    saga = CheckoutSaga.objects.get(pk=response.data["checkout_id"])
    monkeypatch.setattr(checkout_tasks, "get_payment_provider", lambda: QueueProvider([_success_result()]))
    actual_confirm = checkout_services.confirm_sale

    def crash_after_confirm(reservation_id):
        actual_confirm(reservation_id)
        raise RuntimeError("simulated worker crash during inventory confirmation")

    monkeypatch.setattr(checkout_services, "confirm_sale", crash_after_confirm)
    with pytest.raises(RuntimeError):
        _run_saga(saga)
    inventory.refresh_from_db()
    reservation.refresh_from_db()
    assert (inventory.reserved_qty, inventory.sold_qty) == (2, 0)
    assert reservation.status == Reservation.Status.CHECKOUT_PENDING
    monkeypatch.setattr(checkout_services, "confirm_sale", actual_confirm)

    assert _recover_and_run(saga) == CheckoutSaga.State.COMPLETED
    inventory.refresh_from_db()
    assert (inventory.reserved_qty, inventory.sold_qty) == (0, 2)
    assert CustomerOrder.objects.filter(saga=saga).count() == 1


def test_crash_during_compensation_rolls_back_then_recovers(active_reservation, monkeypatch):
    reservation, inventory = active_reservation
    response = _start_checkout(reservation)
    saga = CheckoutSaga.objects.get(pk=response.data["checkout_id"])
    monkeypatch.setattr(checkout_tasks, "get_payment_provider", lambda: QueueProvider([_decline_result()]))
    actual_release = checkout_services.release_stock

    def crash_after_release(*args, **kwargs):
        actual_release(*args, **kwargs)
        raise RuntimeError("simulated worker crash during compensation")

    monkeypatch.setattr(checkout_services, "release_stock", crash_after_release)
    with pytest.raises(RuntimeError):
        _run_saga(saga)
    inventory.refresh_from_db()
    reservation.refresh_from_db()
    assert (inventory.reserved_qty, inventory.available_qty) == (2, 8)
    assert reservation.status == Reservation.Status.CHECKOUT_PENDING
    monkeypatch.setattr(checkout_services, "release_stock", actual_release)

    assert _recover_and_run(saga) == CheckoutSaga.State.COMPENSATED
    inventory.refresh_from_db()
    assert (inventory.reserved_qty, inventory.available_qty) == (0, 10)
    assert inventory.movements.filter(movement_type=InventoryMovement.MovementType.RELEASE).count() == 1
    assert not CustomerOrder.objects.filter(saga=saga).exists()
