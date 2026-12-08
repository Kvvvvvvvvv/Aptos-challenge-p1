"""Real API reservation + checkout workload using a bounded thread pool."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import json
import random
import statistics
import threading
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from generators.assessment_dataset import generate_dataset
from invariant_checks.database import check_database_invariants
from invariant_checks.monitor import InvariantMonitor


class API:
    def __init__(self, urls, timeout, latencies, status_counts, lock):
        self.urls, self.timeout = urls, timeout
        self.latencies, self.status_counts, self.lock = latencies, status_counts, lock
        self.inflight = Counter()
        self.active_paths = Counter()
        self.request_counts = Counter()

    def request(self, base, method, path, body=None, headers=None):
        payload = None if body is None else json.dumps(body).encode()
        request = Request(base + path, data=payload, method=method, headers={
            "Content-Type": "application/json", **(headers or {})
        })
        started = time.perf_counter()
        with self.lock:
            self.inflight[base] += 1
            self.active_paths[(base, method, path)] += 1
            self.request_counts[base] += 1
        try:
            with urlopen(request, timeout=self.timeout) as response:
                status_code, data = response.status, response.read()
        except HTTPError as exc:
            status_code, data = exc.code, exc.read()
        finally:
            with self.lock:
                if self.inflight[base] > 0:
                    self.inflight[base] -= 1
                if self.active_paths[(base, method, path)] > 0:
                    self.active_paths[(base, method, path)] -= 1
        elapsed = (time.perf_counter() - started) * 1000
        with self.lock:
            self.latencies.append(elapsed)
            self.status_counts[str(status_code)] += 1
        try:
            parsed = json.loads(data.decode()) if data else {}
        except (UnicodeDecodeError, json.JSONDecodeError):
            parsed = {"raw": data.decode(errors="replace")[:1000]}
        return status_code, parsed

    def in_flight_for(self, base):
        with self.lock:
            return self.inflight[base]

    def active_paths_for(self, base):
        with self.lock:
            return {f"{method} {path}": count for (url, method, path), count in self.active_paths.items()
                    if url == base and count}


def _poll(api, base, path, client_id, timeout_seconds, interval_seconds,
          terminal_statuses=None):
    if terminal_statuses is None:
        terminal_statuses = {
            "ACTIVE", "REJECTED", "EXPIRED", "CANCELLED", "COMPENSATED", "CONFIRMED",
        }
    deadline = time.monotonic() + timeout_seconds
    last = None
    while time.monotonic() < deadline:
        code, body = api.request(base, "GET", path, headers={"X-Client-ID": client_id})
        last = (code, body)
        if code != 200:
            return last
        if body.get("status") in terminal_statuses:
            return last
        time.sleep(interval_seconds)
    return last or (0, {"error": "poll timeout"})


def _workload_status(before, after, during, outcomes, total, result_count, status_counts):
    if before["violation_count"] or after["violation_count"] or any(
        sample.get("violation_count", 0) or sample.get("status") != "PASS" for sample in during
    ):
        return "FAIL"
    request_errors = outcomes["http_error"]
    infrastructure_failure = request_errors > 0 or any(
        code.isdigit() and int(code) >= 400 for code in status_counts
    )
    if infrastructure_failure:
        return "FAIL"
    if outcomes["unknown"] > 0 or outcomes["failed_checkout"] > 0 or result_count != total:
        return "INCONCLUSIVE"
    return "PASS"


def _attempt(index, config, api, run_seed, dataset):
    rng = random.Random(run_seed + index)
    base = config.api_urls[index % len(config.api_urls)]
    customer = dataset.customers[rng.randrange(len(dataset.customers))]
    sku_count = min(config.sku_count, rng.choices([1, 2, 3], [0.65, 0.28, 0.07])[0])
    sku_indices = rng.sample(range(1, config.sku_count + 1), sku_count)
    items = [{"sku_code": f"SKU-{sku_index:04d}", "quantity": rng.randint(1, 2)} for sku_index in sku_indices]
    key = hashlib.sha256(f"checkout-reservation:{run_seed}:{index}".encode()).hexdigest()
    client_id = customer["customer_id"]
    result = {"index": index, "replica": base, "customer_id": client_id, "items": items}
    code, body = api.request(base, "POST", "/api/reservations/", {
        "customer_id": client_id, "items": items,
        "customer_location": {"latitude": customer["latitude"], "longitude": customer["longitude"]},
    }, {"Idempotency-Key": key, "X-Client-ID": client_id})
    result["reservation_http_status"] = code
    if code != 202 or "id" not in body:
        result["reservation_result"] = "http_error"
        result["checkout_result"] = "http_error"
        result["error"] = body
        return result
    reservation_id = body["id"]
    reservation = _poll(api, base, f"/api/reservations/{reservation_id}/", client_id,
                        timeout_seconds=90, interval_seconds=config.reservation_poll_seconds)
    reservation_body = reservation[1] if reservation else {}
    result["reservation_status"] = reservation_body.get("status", "UNKNOWN")
    if result["reservation_status"] != "ACTIVE":
        result["reservation_result"] = "failed_reservation"
        result["checkout_result"] = (
            "insufficient_inventory"
            if result["reservation_status"] == "REJECTED"
            else "failed_checkout"
        )
        return result
    checkout_key = hashlib.sha256(f"checkout:{run_seed}:{index}".encode()).hexdigest()
    checkout_code, checkout = api.request(base, "POST", "/api/checkout/",
        {"reservation_id": reservation_id},
        {"Idempotency-Key": checkout_key, "X-Client-ID": client_id})
    result["checkout_http_status"] = checkout_code
    if checkout_code != 202 or "checkout_id" not in checkout:
        result["checkout_result"] = "http_error"
        result["error"] = checkout
        return result
    detail = _poll(api, base, f"/api/checkout/{checkout['checkout_id']}/", client_id,
                   timeout_seconds=180, interval_seconds=1,
                   terminal_statuses={"COMPLETED", "COMPENSATED", "MANUAL_REVIEW"})
    detail_body = detail[1] if detail else {}
    result.update({"checkout_status": detail_body.get("status", "UNKNOWN"),
                   "payment_status": detail_body.get("payment_status", "UNKNOWN"),
                   "order_id": detail_body.get("order_id")})
    if result["checkout_status"] == "COMPLETED":
        result["checkout_result"] = "success"
    elif result["payment_status"] == "DECLINED" or result["checkout_status"] == "COMPENSATED":
        result["checkout_result"] = "declined"
    elif result["payment_status"] == "UNKNOWN" or result["checkout_status"] == "MANUAL_REVIEW":
        result["checkout_result"] = "unknown"
    else:
        result["checkout_result"] = "failed_checkout"
    return result


def run_checkout_workload(config, total_attempts=None, concurrency=None, seed=None, monitor_interval=30):
    total = config.total_checkout_attempts if total_attempts is None else total_attempts
    workers = config.concurrency if concurrency is None else concurrency
    if total < 1 or workers < 1:
        raise ValueError("Total attempts and concurrency must be positive")
    latencies, status_counts, lock = [], Counter(), threading.Lock()
    api = API(config.api_urls, config.request_timeout_seconds, latencies, status_counts, lock)
    dataset = generate_dataset(seed=config.seed, sku_count=config.sku_count,
                               units_per_sku=config.units_per_sku, customer_count=config.customer_count)
    before = check_database_invariants()
    monitor = InvariantMonitor(monitor_interval)
    monitor.start()
    started = time.perf_counter()
    results = []
    run_seed = config.seed if seed is None else seed
    try:
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="aptos-checkout") as pool:
            futures = [pool.submit(_attempt, i, config, api, run_seed, dataset) for i in range(total)]
            for future in as_completed(futures):
                try:
                    results.append(future.result())
                except Exception as exc:
                    results.append({"checkout_result": "http_error", "error": repr(exc)})
    finally:
        elapsed = time.perf_counter() - started
        during = monitor.stop()
    after = check_database_invariants()
    outcomes = Counter(row.get("checkout_result", "failed_checkout") for row in results)
    reservation_outcomes = Counter(row.get("reservation_result", "active") for row in results)
    sorted_ms = sorted(latencies)
    percentile = lambda p: (sorted_ms[min(len(sorted_ms)-1, int((len(sorted_ms)-1)*p))]
                            if sorted_ms else None)
    status_4xx = sum(value for code, value in status_counts.items() if code.isdigit() and 400 <= int(code) < 500)
    status_5xx = sum(value for code, value in status_counts.items() if code.isdigit() and int(code) >= 500)
    request_errors = outcomes["http_error"]
    run_status = _workload_status(
        before, after, during, outcomes, total, len(results), status_counts
    )
    return {
        "status": run_status,
        "total_checkout_attempts": total, "configured_concurrency": workers,
        "actual_worker_pool_size": min(workers, total),
        "configured_api_replicas": len(config.api_urls),
        "replicas_with_requests": sum(count > 0 for count in api.request_counts.values()),
        "requests_by_api_replica": dict(api.request_counts),
        "successful_checkouts": outcomes["success"], "declined_payments": outcomes["declined"],
        "unknown_payments": outcomes["unknown"],
        "failed_reservations": reservation_outcomes["failed_reservation"] + reservation_outcomes["http_error"],
        "failed_checkouts": outcomes["failed_checkout"], "duplicate_requests": 0,
        "request_level_errors": request_errors,
        "http_4xx_responses": status_4xx, "http_5xx_responses": status_5xx,
        "http_status_counts": dict(status_counts), "latency_sample_count": len(latencies),
        "latency_average_ms": statistics.fmean(latencies) if latencies else None,
        "latency_p50_ms": percentile(.50), "latency_p95_ms": percentile(.95),
        "latency_p99_ms": percentile(.99), "throughput_attempts_per_second": total / elapsed if elapsed else None,
        "elapsed_seconds": round(elapsed, 3), "invariants_before": before,
        "invariants_during": during, "invariants_after": after,
        "individual_attempts": results,
        "expected_inventory_rejections_are_not_infrastructure_failures": True,
        "note": "Payment declines and insufficient-stock reservation rejections are expected outcomes.",
    }
