"""Provider boundary and persistent deterministic-behavior mock adapter."""
from dataclasses import dataclass
import secrets
from typing import Protocol
from uuid import uuid4

from django.db import transaction

from apps.payments.models import MockProviderTransaction, Payment


@dataclass(frozen=True)
class ProviderResult:
    status: str
    provider_reference: str | None
    response: dict
    failure_reason: str | None = None


class ProviderTimeout(Exception):
    """The provider did not return a definitive result to the caller."""

    def __init__(self, message="provider outcome is unknown", *, provider_reference=None):
        super().__init__(message)
        self.provider_reference = provider_reference


class PaymentProvider(Protocol):
    def initiate(self, *, idempotency_key: str, amount: str, currency: str) -> ProviderResult: ...

    def lookup(self, *, provider_reference: str | None, idempotency_key: str) -> ProviderResult | None: ...


class MockPaymentProvider:
    """Assessment mock: 80% success, 15% decline, 5% initially unknown.

    Its provider-side ledger is persisted separately from the checkout Payment
    row. A repeated initiation with the same key returns the existing result.
    Unknown results resolve only through a later lookup.
    """

    def _new_decision(self):
        roll = secrets.randbelow(100)
        if roll < 80:
            return MockProviderTransaction.Status.SUCCEEDED, None
        if roll < 95:
            return MockProviderTransaction.Status.DECLINED, None
        final_status = (
            MockProviderTransaction.Status.SUCCEEDED
            if secrets.randbelow(2) == 0
            else MockProviderTransaction.Status.DECLINED
        )
        return MockProviderTransaction.Status.PENDING, final_status

    @staticmethod
    def _result(row):
        status = (
            Payment.Status.UNKNOWN
            if row.status == MockProviderTransaction.Status.PENDING
            else row.status
        )
        failure = "MOCK_PAYMENT_DECLINED" if status == Payment.Status.DECLINED else None
        return ProviderResult(
            status=status,
            provider_reference=row.provider_reference,
            response=dict(row.response),
            failure_reason=failure,
        )

    def initiate(self, *, idempotency_key: str, amount: str, currency: str) -> ProviderResult:
        del amount, currency  # The mock never stores card or account credentials.
        status, resolution_status = self._new_decision()
        defaults = {
            "provider_reference": f"mock_{uuid4().hex}",
            "status": status,
            "resolution_status": resolution_status,
            "response": {"provider": "mock", "initial_status": status},
        }
        with transaction.atomic():
            row, _ = MockProviderTransaction.objects.get_or_create(
                provider_idempotency_key=idempotency_key,
                defaults=defaults,
            )
            row = MockProviderTransaction.objects.select_for_update().get(pk=row.pk)
            return self._result(row)

    def lookup(self, *, provider_reference: str | None, idempotency_key: str) -> ProviderResult | None:
        with transaction.atomic():
            row = MockProviderTransaction.objects.select_for_update().filter(
                provider_idempotency_key=idempotency_key
            ).first()
            if row is None and provider_reference:
                row = MockProviderTransaction.objects.select_for_update().filter(
                    provider_reference=provider_reference
                ).first()
            if row is None:
                return None
            if row.status == MockProviderTransaction.Status.PENDING:
                row.reconciliation_count += 1
                if row.reconciliation_count >= 2:
                    row.status = row.resolution_status
                    row.response = {
                        "provider": "mock",
                        "resolved_after_reconciliation": row.status,
                    }
                row.save(update_fields=["reconciliation_count", "status", "response", "updated_at"])
            return self._result(row)


def get_payment_provider() -> PaymentProvider:
    """Return the configured adapter; Phase 3 deliberately ships only the mock."""
    return MockPaymentProvider()
