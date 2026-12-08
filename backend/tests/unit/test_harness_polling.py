from pathlib import Path
import sys
from collections import Counter

import pytest

HARNESS_ROOT = Path(__file__).resolve().parents[3] / "harness"
sys.path.insert(0, str(HARNESS_ROOT.resolve()))

from load_tests.checkout_workload import _poll, _workload_status, run_checkout_workload  # noqa: E402
from invariant_checks.database import check_database_invariants  # noqa: E402


class SequenceAPI:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.calls = 0

    def request(self, *_args, **_kwargs):
        self.calls += 1
        return next(self.responses)


def test_checkout_poller_waits_for_unknown_payment_reconciliation():
    api = SequenceAPI([
        (200, {"status": "PAYMENT_UNKNOWN", "payment_status": "UNKNOWN"}),
        (200, {"status": "COMPLETED", "payment_status": "SUCCEEDED"}),
    ])

    result = _poll(
        api,
        "http://api",
        "/api/checkout/1/",
        "customer-1",
        timeout_seconds=1,
        interval_seconds=0,
        terminal_statuses={"COMPLETED", "COMPENSATED", "MANUAL_REVIEW"},
    )

    assert result[1]["status"] == "COMPLETED"
    assert api.calls == 2


def test_checkout_workload_rejects_zero_attempts_instead_of_using_default():
    class Config:
        total_checkout_attempts = 5
        concurrency = 2

    with pytest.raises(ValueError, match="must be positive"):
        run_checkout_workload(Config(), total_attempts=0, concurrency=1)


@pytest.mark.django_db
def test_database_invariant_checker_handles_an_empty_test_database():
    result = check_database_invariants()

    assert result["status"] == "PASS"
    assert result["violation_count"] == 0
    assert result["inventory_rows_checked"] == 0


def test_workload_status_does_not_pass_request_errors_or_unresolved_payments():
    clean = {"violation_count": 0}

    assert _workload_status(clean, clean, [], Counter(), 1, 1, {"409": 1}) == "FAIL"
    assert _workload_status(clean, clean, [], Counter({"unknown": 1}), 1, 1, {"200": 1}) == "INCONCLUSIVE"
    assert _workload_status(clean, clean, [], Counter({"success": 1}), 1, 1, {"200": 1}) == "PASS"
