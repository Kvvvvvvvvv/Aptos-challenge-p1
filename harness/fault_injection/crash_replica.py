"""Kill one explicitly selected Compose API replica with SIGKILL during traffic."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import replace
import json
import subprocess
import time

from django.db import close_old_connections

from invariant_checks.database import check_database_invariants
from load_tests.checkout_workload import API, _attempt
from generators.assessment_dataset import generate_dataset


ALLOWED_TARGETS = {"backend-1", "backend-2"}


def _docker(*args, timeout=30):
    return subprocess.run(["docker", "compose", *args], check=True, capture_output=True,
                          text=True, timeout=timeout)


def _wait_healthy(api, url, timeout=90):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        try:
            code, body = api.request(url, "GET", "/health/")
            if code == 200 and body.get("status") == "ok":
                return True
            last = {"status": code, "body": body}
        except Exception as exc:
            last = repr(exc)
        time.sleep(2)
    return False, last


def run_crash_during_checkout(config, target="backend-1", attempts=1000, concurrency=100,
                              failure_delay=None, seed=None):
    if target not in ALLOWED_TARGETS:
        raise ValueError(f"Target must be one of {sorted(ALLOWED_TARGETS)}")
    survivor = "backend-2" if target == "backend-1" else "backend-1"
    target_url, survivor_url = config.api_urls[:2] if target == "backend-1" else config.api_urls[1::-1]
    started = time.time()
    target_ids = _docker("ps", "-q", target).stdout.splitlines()
    if len(target_ids) != 1:
        raise RuntimeError(f"Expected exactly one running {target} container, found {len(target_ids)}")
    container_id = target_ids[0].strip()
    label_result = subprocess.run(["docker", "inspect", "--format",
        '{{ index .Config.Labels "com.docker.compose.service" }}', container_id],
        check=True, capture_output=True, text=True, timeout=10)
    label = label_result.stdout.strip()
    if label != target:
        raise RuntimeError(f"Container {container_id} belongs to Compose service {label!r}, not {target!r}")
    # Compose's service-scoped `kill` command is restricted to an allow-listed
    # target above; never accept a raw container ID or arbitrary service name.
    before = check_database_invariants()
    latencies, statuses, lock = [], Counter(), __import__("threading").Lock()
    api = API((target_url, survivor_url), config.request_timeout_seconds, latencies, statuses, lock)
    run_config = replace(config, api_urls=(target_url, survivor_url))
    run_seed = config.seed if seed is None else seed
    dataset = generate_dataset(seed=config.seed, sku_count=config.sku_count,
                               units_per_sku=config.units_per_sku, customer_count=config.customer_count)
    future_results = []
    pool = ThreadPoolExecutor(max_workers=concurrency, thread_name_prefix="crash-checkout")
    futures = [pool.submit(_attempt, i, run_config, api, run_seed + 77, dataset) for i in range(attempts)]
    delay = config.failure_injection_seconds if failure_delay is None else failure_delay
    time.sleep(max(0, delay))
    active_at_kill = api.active_paths_for(target_url)
    killed_at = time.time()
    target_killed = False
    try:
        _docker("kill", "--signal", "SIGKILL", target)
        target_killed = True
        inspect = subprocess.run(["docker", "inspect", "--format", "{{.State.ExitCode}}", container_id],
                                 capture_output=True, text=True, timeout=10)
        exit_code = inspect.stdout.strip() if inspect.returncode == 0 else None
        survivor_api = API((survivor_url,), config.request_timeout_seconds, latencies, statuses, lock)
        survivor_health = _wait_healthy(survivor_api, survivor_url, timeout=20)
        survivor_data = survivor_api.request(survivor_url, "GET", "/api/inventory/")[0] if survivor_health is True else None
        for future in as_completed(futures):
            try:
                future_results.append(future.result())
            except Exception as exc:
                future_results.append({"checkout_result": "http_error", "error": repr(exc)})
    finally:
        pool.shutdown(wait=True)
        if target_killed:
            _docker("up", "-d", target)
    restart_health = _wait_healthy(survivor_api, target_url, timeout=120)
    close_old_connections()
    after = check_database_invariants()
    saw_checkout_inflight = any(path.startswith("POST /api/checkout/") for path in active_at_kill)
    status = "PASS" if exit_code == "137" and survivor_health is True and survivor_data == 200 and \
             restart_health is True and before["violation_count"] == 0 and after["violation_count"] == 0 \
             and saw_checkout_inflight else "INCONCLUSIVE"
    return {"status": status, "scenario": "API replica SIGKILL during mixed reservation/checkout traffic",
            "failure_point_requested": "checkout HTTP request in flight",
            "docker_compose_service": target, "surviving_service": survivor,
            "target_container_id": container_id, "compose_label_probe": label,
            "injection_method": "docker compose kill --signal SIGKILL", "exit_code": exit_code,
            "active_requests_at_kill": active_at_kill, "checkout_request_in_flight": saw_checkout_inflight,
            "survivor_health": survivor_health, "survivor_inventory_http_status": survivor_data,
            "restarted_replica_health": restart_health, "attempts_submitted": attempts,
            "configured_concurrency": concurrency, "completed_attempt_records": len(future_results),
            "checkout_outcomes": dict(Counter(row.get("checkout_result", "failed") for row in future_results)),
            "started_epoch": started, "killed_epoch": killed_at,
            "invariants_before": before, "invariants_after": after,
            "limitation": "The application processes payment in Celery workers, not the API replica. This kill proves API failover only; worker crash windows are reported separately and require worker instrumentation."}
