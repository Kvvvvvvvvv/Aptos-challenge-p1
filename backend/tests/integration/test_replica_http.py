"""End-to-end duplicate-create/cancel checks against both running API replicas.

Run inside a live Compose stack after `seed_inventory`, using the two replica
URL environment variables configured on the backend-1 service.
"""
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from uuid import uuid4

import pytest


REPLICA_1 = os.getenv("BACKEND_REPLICA_1_URL")
REPLICA_2 = os.getenv("BACKEND_REPLICA_2_URL")
pytestmark = pytest.mark.skipif(
    not (REPLICA_1 and REPLICA_2), reason="requires two running Compose API replicas"
)


def _request(base_url, method, path, *, body=None, key=None, client_id=None):
    headers = {"Accept": "application/json"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    if key:
        headers["Idempotency-Key"] = key
    if client_id:
        headers["X-Client-ID"] = client_id
    payload = json.dumps(body).encode("utf-8") if body is not None else None
    request = Request(f"{base_url.rstrip('/')}{path}", data=payload, headers=headers, method=method)
    try:
        response = urlopen(request, timeout=10)
    except HTTPError as exc:
        response = exc
    return response.code, json.loads(response.read().decode("utf-8"))


def _allocation_inventory_snapshots(base_url, reservation):
    snapshots = {}
    for item in reservation["items"]:
        for allocation in item["allocations"]:
            key = (item["sku_code"], allocation["fulfilment_node_code"])
            path = "/api/inventory/?" + urlencode(
                {"sku_code": key[0], "fulfilment_node_code": key[1]}
            )
            code, rows = _request(base_url, "GET", path)
            assert code == 200 and len(rows) == 1
            snapshots[key] = rows[0]
    return snapshots


def test_duplicate_writes_across_replicas_share_one_hold_and_release():
    client_id = f"replica-check-{uuid4()}"
    create_key = f"create-{uuid4()}"
    sku_code = os.getenv("REPLICA_TEST_SKU", "SKU-0001")
    payload = {
        "customer_id": client_id,
        "items": [{"sku_code": sku_code, "quantity": 1}],
    }

    with ThreadPoolExecutor(max_workers=2) as pool:
        creates = list(
            pool.map(
                lambda base: _request(
                    base,
                    "POST",
                    "/api/reservations/",
                    body=payload,
                    key=create_key,
                    client_id=client_id,
                ),
                (REPLICA_1, REPLICA_2),
            )
        )
    assert [code for code, _ in creates] == [202, 202]
    assert creates[0][1] == creates[1][1]
    reservation_id = creates[0][1]["id"]

    deadline = time.monotonic() + 30
    reservation = None
    while time.monotonic() < deadline:
        code, reservation = _request(REPLICA_2, "GET", f"/api/reservations/{reservation_id}/")
        assert code == 200
        if reservation["status"] != "PENDING":
            break
        time.sleep(0.25)
    assert reservation["status"] == "ACTIVE", reservation
    before = _allocation_inventory_snapshots(REPLICA_1, reservation)

    cancel_key = f"cancel-{uuid4()}"
    with ThreadPoolExecutor(max_workers=2) as pool:
        cancels = list(
            pool.map(
                lambda base: _request(
                    base,
                    "POST",
                    f"/api/reservations/{reservation_id}/cancel/",
                    body={},
                    key=cancel_key,
                    client_id=client_id,
                ),
                (REPLICA_1, REPLICA_2),
            )
        )
    assert [code for code, _ in cancels] == [200, 200]
    assert cancels[0][1] == cancels[1][1]
    assert cancels[0][1]["status"] == "CANCELLED"

    final = _request(REPLICA_2, "GET", f"/api/reservations/{reservation_id}/")[1]
    assert final["status"] == "CANCELLED"
    allocations_by_inventory = {}
    for item in reservation["items"]:
        for allocation in item["allocations"]:
            key = (item["sku_code"], allocation["fulfilment_node_code"])
            allocations_by_inventory[key] = (
                allocations_by_inventory.get(key, 0) + allocation["quantity"]
            )
    for key, quantity in allocations_by_inventory.items():
        path = "/api/inventory/?" + urlencode(
            {"sku_code": key[0], "fulfilment_node_code": key[1]}
        )
        code, rows = _request(REPLICA_1, "GET", path)
        assert code == 200 and len(rows) == 1
        row = rows[0]
        original = before[key]
        assert row["available_qty"] == original["available_qty"] + quantity
        assert row["reserved_qty"] == original["reserved_qty"] - quantity
        assert row["sold_qty"] + row["reserved_qty"] + row["available_qty"] == row["initial_qty"]


def test_checkout_race_across_replicas_creates_one_saga_and_resolves_payment():
    client_id = f"replica-checkout-{uuid4()}"
    sku_code = os.getenv("REPLICA_TEST_SKU", "SKU-0001")
    reservation_payload = {
        "customer_id": client_id,
        "items": [{"sku_code": sku_code, "quantity": 1}],
    }
    reservation_code, created = _request(
        REPLICA_1,
        "POST",
        "/api/reservations/",
        body=reservation_payload,
        key=f"reservation-{uuid4()}",
        client_id=client_id,
    )
    assert reservation_code == 202
    reservation_id = created["id"]
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        _, reservation = _request(REPLICA_2, "GET", f"/api/reservations/{reservation_id}/")
        if reservation["status"] != "PENDING":
            break
        time.sleep(0.25)
    assert reservation["status"] == "ACTIVE", reservation

    checkout_key = f"checkout-{uuid4()}"
    with ThreadPoolExecutor(max_workers=2) as pool:
        checkouts = list(
            pool.map(
                lambda base: _request(
                    base,
                    "POST",
                    "/api/checkout/",
                    body={"reservation_id": reservation_id},
                    key=checkout_key,
                    client_id=client_id,
                ),
                (REPLICA_1, REPLICA_2),
            )
        )
    assert [code for code, _ in checkouts] == [202, 202]
    assert checkouts[0][1] == checkouts[1][1]
    checkout_id = checkouts[0][1]["checkout_id"]

    deadline = time.monotonic() + 60
    checkout = None
    while time.monotonic() < deadline:
        code, checkout = _request(REPLICA_2, "GET", f"/api/checkout/{checkout_id}/")
        assert code == 200
        if checkout["status"] in {"COMPLETED", "COMPENSATED", "MANUAL_REVIEW"}:
            break
        time.sleep(0.25)
    assert checkout["status"] in {"COMPLETED", "COMPENSATED", "MANUAL_REVIEW"}, checkout
    reservation = _request(REPLICA_1, "GET", f"/api/reservations/{reservation_id}/")[1]
    assert reservation["status"] in {"CONFIRMED", "COMPENSATED", "CHECKOUT_PENDING"}
    assert checkout["payment_status"] in {"SUCCEEDED", "DECLINED", "UNKNOWN"}
