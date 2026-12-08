"""Real-time six-minute hold expiry observation against live APIs and DB."""
import hashlib
import time

from apps.inventory.models import InventoryMovement
from apps.reservations.models import Reservation
from generators.assessment_dataset import generate_dataset
from invariant_checks.database import check_database_invariants
from invariant_checks.monitor import InvariantMonitor
from load_tests.checkout_workload import API, _poll


def _create_active(api, config, dataset, index):
    customer = dataset.customers[index]
    base = config.api_urls[index % len(config.api_urls)]
    sku = f"SKU-{(index % config.sku_count) + 1:04d}"
    key = hashlib.sha256(f"expiry-observation:{config.seed}:{index}".encode()).hexdigest()
    code, body = api.request(base, "POST", "/api/reservations/", {
        "customer_id": customer["customer_id"], "items": [{"sku_code": sku, "quantity": 1}],
        "customer_location": {"latitude": customer["latitude"], "longitude": customer["longitude"]},
    }, {"Idempotency-Key": key, "X-Client-ID": customer["customer_id"]})
    if code != 202:
        raise RuntimeError(f"Reservation create returned HTTP {code}: {body}")
    detail = _poll(api, base, body["status_url"], customer["customer_id"], 90,
                   config.reservation_poll_seconds)
    if not detail or detail[1].get("status") != "ACTIVE":
        raise RuntimeError(f"Reservation did not become ACTIVE: {detail}")
    return {"base": base, "customer_id": customer["customer_id"], "reservation_id": body["id"],
            "status_url": body["status_url"], "sku": sku}


def run_six_minute_observation(config, observation_seconds=360):
    if observation_seconds < 360:
        raise ValueError("The assessment observation must be at least six minutes (360 seconds).")
    before = check_database_invariants()
    latencies, statuses, lock = [], {}, __import__("threading").Lock()
    api = API(config.api_urls, config.request_timeout_seconds, latencies, statuses, lock)
    dataset = generate_dataset(seed=config.seed, sku_count=config.sku_count,
                               units_per_sku=config.units_per_sku, customer_count=config.customer_count)
    untouched = _create_active(api, config, dataset, 0)
    checked_out = _create_active(api, config, dataset, 1)
    checkout_key = hashlib.sha256(f"expiry-checkout:{config.seed}".encode()).hexdigest()
    checkout_code, checkout_body = api.request(checked_out["base"], "POST", "/api/checkout/",
        {"reservation_id": checked_out["reservation_id"]},
        {"Idempotency-Key": checkout_key, "X-Client-ID": checked_out["customer_id"]})
    if checkout_code != 202:
        raise RuntimeError(f"Checkout start returned HTTP {checkout_code}: {checkout_body}")
    observed_start = time.time()
    monitor = InvariantMonitor(interval_seconds=30)
    monitor.start()
    time.sleep(observation_seconds)
    during = monitor.stop()

    untouched_row = Reservation.objects.get(pk=untouched["reservation_id"])
    checkout_row = Reservation.objects.get(pk=checked_out["reservation_id"])
    release_movements_before = InventoryMovement.objects.filter(
        reference_type="reservation", reference_id=str(untouched_row.pk), movement_type="RELEASE"
    ).count()
    # Duplicate delivery of the actual expiry task after Beat has had the full
    # observation window. A completed expiry must not create a second movement.
    from apps.reservations.tasks import expire_reservation
    duplicate_task_results = []
    for _ in range(2):
        try:
            result = expire_reservation.apply(args=[str(untouched_row.pk)], throw=True).get()
            duplicate_task_results.append({"result": result})
        except Exception as exc:
            duplicate_task_results.append({"expected_terminal_exception": type(exc).__name__, "message": str(exc)})
    release_movements_after = InventoryMovement.objects.filter(
        reference_type="reservation", reference_id=str(untouched_row.pk), movement_type="RELEASE"
    ).count()
    checkout_detail = _poll(api, checked_out["base"], checkout_body["status_url"],
        checked_out["customer_id"], timeout_seconds=10, interval_seconds=1)
    checkout_status = checkout_detail[1].get("status") if checkout_detail else "UNKNOWN"
    payment_status = checkout_detail[1].get("payment_status") if checkout_detail else "UNKNOWN"
    after = check_database_invariants()
    untouched_status = Reservation.objects.get(pk=untouched_row.pk).status
    checkout_status_reservation = Reservation.objects.get(pk=checkout_row.pk).status
    expected = untouched_status == Reservation.Status.EXPIRED and \
               checkout_status_reservation != Reservation.Status.EXPIRED and \
               release_movements_after == 1 and release_movements_before <= 1 and \
               after["violation_count"] == 0 and not any(s.get("violation_count", 0) for s in during)
    unknown_retained = None
    if payment_status == "UNKNOWN":
        reservation = Reservation.objects.get(pk=checkout_row.pk)
        allocations = list(reservation.items.values_list("allocations__inventory__reserved_qty",
                                                           "allocations__allocated_quantity"))
        unknown_retained = all(reserved is not None and reserved >= qty for reserved, qty in allocations)
    return {
        "status": "PASS" if expected and (unknown_retained is not False) else "FAIL",
        "scenario": "real-time six-minute reservation expiry and checkout ownership",
        "observation_seconds": observation_seconds, "started_epoch": observed_start,
        "ended_epoch": time.time(), "untouched_reservation_id": str(untouched_row.pk),
        "untouched_status": untouched_status, "release_movements_before_duplicate_delivery": release_movements_before,
        "release_movements_after_duplicate_delivery": release_movements_after,
        "duplicate_expiry_task_results": duplicate_task_results,
        "checkout_reservation_id": str(checkout_row.pk),
        "checkout_reservation_status": checkout_status_reservation,
        "checkout_saga_status": checkout_status, "payment_status": payment_status,
        "unknown_payment_retained_stock": unknown_retained,
        "unknown_payment_observed": payment_status == "UNKNOWN",
        "invariants_before": before, "invariants_during": during, "invariants_after": after,
        "note": "CHECKOUT_PENDING, UNKNOWN, completed sales, and compensation are reported separately; reserved stock is not required to be zero.",
    }
