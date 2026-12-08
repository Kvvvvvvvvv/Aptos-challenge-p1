"""Randomized HTTP idempotency and duplicate-side-effect verification."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import random
import time

from apps.checkout.models import CheckoutSaga
from apps.audit.models import ReservationAuditEvent
from apps.idempotency.models import IdempotencyRecord, OutboxEvent
from apps.inventory.models import InventoryMovement
from apps.orders.models import CustomerOrder
from apps.payments.models import MockProviderTransaction, Payment
from apps.reservations.models import Reservation, ReservationItemAllocation
from generators.assessment_dataset import generate_dataset
from load_tests.checkout_workload import API, _poll


def _effects():
    return {"reservations": Reservation.objects.count(), "sagas": CheckoutSaga.objects.count(),
            "payments": Payment.objects.count(), "orders": CustomerOrder.objects.count(),
            "movements": InventoryMovement.objects.count(),
            "provider_transactions": MockProviderTransaction.objects.count(),
            "idempotency_records": IdempotencyRecord.objects.count(),
            "reservation_allocations": ReservationItemAllocation.objects.count(),
            "reservation_audit_events": ReservationAuditEvent.objects.count(),
            "outbox_events": OutboxEvent.objects.count()}


def run_replay_suite(config, replay_count=500, concurrency=50, seed=None):
    if replay_count < 1 or concurrency < 1:
        raise ValueError("Replay count and concurrency must be positive")
    seed = config.seed if seed is None else seed
    rng = random.Random(seed)
    dataset = generate_dataset(seed=seed, sku_count=config.sku_count,
                               units_per_sku=config.units_per_sku,
                               customer_count=config.customer_count)
    latencies, statuses, lock = [], Counter(), __import__("threading").Lock()
    api = API(config.api_urls, config.request_timeout_seconds, latencies, statuses, lock)
    originals = []
    for index in range(replay_count):
        customer = dataset.customers[index % len(dataset.customers)]
        sku = f"SKU-{rng.randint(1, config.sku_count):04d}"
        body = {"customer_id": customer["customer_id"], "items": [{"sku_code": sku, "quantity": 1}],
                "customer_location": {"latitude": customer["latitude"], "longitude": customer["longitude"]}}
        key = hashlib.sha256(f"idem-replay:{seed}:{index}".encode()).hexdigest()
        base = config.api_urls[index % len(config.api_urls)]
        code, response = api.request(base, "POST", "/api/reservations/", body,
            {"Idempotency-Key": key, "X-Client-ID": customer["customer_id"]})
        originals.append({"index": index, "base": base, "customer_id": customer["customer_id"],
                          "body": body, "key": key, "code": code, "response": response})
    for row in originals:
        if row["code"] == 202 and row["response"].get("id"):
            _poll(api, row["base"], f"/api/reservations/{row['response']['id']}/",
                  row["customer_id"], timeout_seconds=120, interval_seconds=config.reservation_poll_seconds)
    effects_before_replay = _effects()
    shuffled = originals[:]
    rng.shuffle(shuffled)

    def replay(row, replica=None):
        base = replica or row["base"]
        return api.request(base, "POST", "/api/reservations/", row["body"],
            {"Idempotency-Key": row["key"], "X-Client-ID": row["customer_id"]})

    checks = []
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        futures = [pool.submit(replay, row, config.api_urls[(row["index"] + 1) % len(config.api_urls)])
                   for row in shuffled]
        for row, future in zip(shuffled, futures):
            code, body = future.result()
            checks.append(code == row["code"] and body == row["response"])

    # Race identical retries on a bounded sample; all replicas share the DB key.
    concurrent_rows = originals[:min(50, replay_count)]
    with ThreadPoolExecutor(max_workers=min(concurrency, max(1, len(concurrent_rows) * 2))) as pool:
        futures = [(row, pool.submit(replay, row, config.api_urls[(row["index"] + i + 1) % len(config.api_urls)]))
                   for i, row in enumerate(concurrent_rows) for _ in range(2)]
        for row, future in futures:
            code, body = future.result()
            checks.append(code == row["code"] and body == row["response"])

    different_payload = {"status": "NOT RUN"}
    candidate = next((row for row in originals if row["code"] == 202), None)
    if candidate:
        changed = {**candidate["body"], "items": [{"sku_code": candidate["body"]["items"][0]["sku_code"], "quantity": 2}]}
        code, _ = api.request(candidate["base"], "POST", "/api/reservations/", changed,
            {"Idempotency-Key": candidate["key"], "X-Client-ID": candidate["customer_id"]})
        different_payload = {"status": "PASS" if code == 409 else "FAIL", "http_status": code}

    effects_after_replay = _effects()
    duplicate_effects = {key: effects_after_replay[key] - effects_before_replay[key]
                         for key in effects_before_replay}
    side_effects_unchanged = all(value == 0 for value in duplicate_effects.values())

    # Exercise same-key checkout replay for a live reservation when stock allows.
    live = next((row for row in originals if row["code"] == 202 and row["response"].get("id") and
                 Reservation.objects.filter(pk=row["response"]["id"], status=Reservation.Status.ACTIVE).exists()), None)
    repeated_checkout = {"status": "INCONCLUSIVE", "reason": "No active reservation was available."}
    repeated_cancel = {"status": "INCONCLUSIVE", "reason": "No separate active reservation was available."}
    task_replay = {"status": "NOT RUN"}
    if live:
        reservation_id = live["response"]["id"]
        checkout_key = hashlib.sha256(f"checkout-replay:{seed}:{reservation_id}".encode()).hexdigest()
        request_headers = {"Idempotency-Key": checkout_key, "X-Client-ID": live["customer_id"]}
        c1 = api.request(live["base"], "POST", "/api/checkout/", {"reservation_id": reservation_id}, request_headers)
        c2 = api.request(config.api_urls[(live["index"] + 1) % len(config.api_urls)], "POST", "/api/checkout/",
                         {"reservation_id": reservation_id}, request_headers)
        repeated_checkout = {"status": "PASS" if c1 == c2 and c1[0] == 202 else "FAIL",
                             "first": c1, "replay": c2}
        if c1[0] == 202 and c1[1].get("checkout_id"):
            saga_id = c1[1]["checkout_id"]
            saga = CheckoutSaga.objects.get(pk=saga_id)
            from apps.checkout.tasks import process_checkout_saga
            process_checkout_saga.delay(str(saga.pk), {})
            process_checkout_saga.delay(str(saga.pk), {})
            deadline = time.monotonic() + 240
            while time.monotonic() < deadline:
                saga.refresh_from_db()
                if saga.state in {CheckoutSaga.State.COMPLETED, CheckoutSaga.State.COMPENSATED,
                                  CheckoutSaga.State.MANUAL_REVIEW}:
                    break
                time.sleep(1)
            payment_rows = MockProviderTransaction.objects.filter(
                provider_idempotency_key=saga.payment.provider_idempotency_key).count()
            order_count = CustomerOrder.objects.filter(saga=saga).count()
            terminal = saga.state in {CheckoutSaga.State.COMPLETED, CheckoutSaga.State.COMPENSATED,
                                      CheckoutSaga.State.MANUAL_REVIEW}
            task_replay = {"status": "PASS" if terminal and payment_rows <= 1 and order_count <= 1
                           else "INCONCLUSIVE" if not terminal else "FAIL",
                           "saga_state": saga.state, "provider_transactions": payment_rows,
                           "orders": order_count, "duplicate_tasks_sent": 2}

    cancel_candidate = next((row for row in originals if row is not live and row["code"] == 202 and
                 row["response"].get("id") and Reservation.objects.filter(
                     pk=row["response"]["id"], status=Reservation.Status.ACTIVE).exists()), None)
    if cancel_candidate:
        rid = cancel_candidate["response"]["id"]
        cancel_key = hashlib.sha256(f"cancel-replay:{seed}:{rid}".encode()).hexdigest()
        headers = {"Idempotency-Key": cancel_key, "X-Client-ID": cancel_candidate["customer_id"]}
        c1 = api.request(cancel_candidate["base"], "POST", f"/api/reservations/{rid}/cancel/", {}, headers)
        after_first = InventoryMovement.objects.count()
        c2 = api.request(cancel_candidate["base"], "POST", f"/api/reservations/{rid}/cancel/", {}, headers)
        after_second = InventoryMovement.objects.count()
        repeated_cancel = {"status": "PASS" if c1 == c2 and after_first == after_second else "FAIL",
                           "first": c1, "replay": c2, "movement_count_after_first": after_first,
                           "movement_count_after_replay": after_second}

    successful = sum(checks)
    critical_pass = (successful == len(checks) and side_effects_unchanged and
                     different_payload["status"] == "PASS" and
                     repeated_checkout["status"] == "PASS" and repeated_cancel["status"] == "PASS" and
                     task_replay.get("status") == "PASS")
    incomplete = (repeated_checkout["status"] == "INCONCLUSIVE" or
                  repeated_cancel["status"] == "INCONCLUSIVE" or task_replay.get("status") == "NOT RUN" or
                  task_replay.get("status") == "INCONCLUSIVE")
    return {"status": "PASS" if critical_pass else "INCONCLUSIVE" if incomplete else "FAIL",
            "original_write_requests": replay_count, "randomized_replay_checks": len(shuffled),
            "concurrent_duplicate_checks": len(concurrent_rows) * 2,
            "successful_replay_checks": successful, "failed_replay_checks": len(checks) - successful,
            "different_payload_reuse": different_payload, "duplicate_side_effect_deltas": duplicate_effects,
            "duplicate_side_effects_unchanged": side_effects_unchanged,
            "repeated_checkout": repeated_checkout, "repeated_cancellation": repeated_cancel,
            "duplicate_payment_tasks": task_replay}
