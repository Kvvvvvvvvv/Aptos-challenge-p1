import pytest
from rest_framework.test import APIClient

from apps.idempotency.models import IdempotencyRecord, OutboxEvent
from apps.inventory.models import FulfilmentNode, Inventory, SKU
from apps.reservations.models import Reservation


pytestmark = pytest.mark.django_db


@pytest.fixture
def api_client():
    node = FulfilmentNode.objects.create(code="API-WH", name="API warehouse", node_type="WAREHOUSE")
    sku = SKU.objects.create(sku_code="API-SKU", name="API item")
    Inventory.objects.create(fulfilment_node=node, sku=sku, initial_qty=10, available_qty=10)
    return APIClient(), sku


def test_create_reservation_persists_request_and_outbox(api_client):
    client, sku = api_client
    response = client.post(
        "/api/reservations/",
        {"customer_ref": "customer-1", "items": [{"sku": sku.sku_code, "quantity": 2}]},
        format="json",
        HTTP_IDEMPOTENCY_KEY="create-reservation-1",
    )

    assert response.status_code == 202
    reservation = Reservation.objects.get(pk=response.data["id"])
    assert reservation.status == Reservation.Status.PENDING
    assert reservation.items.get().requested_quantity == 2
    detail = client.get(f"/api/reservations/{reservation.pk}/")
    assert detail.status_code == 200
    assert detail.data["customer_ref"] == "customer-1"
    assert detail.data["items"][0]["quantity"] == 2
    assert OutboxEvent.objects.get(aggregate_id=reservation.pk).task_name == (
        "apps.reservations.tasks.create_reservation_hold"
    )


def test_same_idempotency_key_replays_original_response(api_client):
    client, sku = api_client
    payload = {"items": [{"sku": sku.sku_code, "quantity": 2}]}
    first = client.post(
        "/api/reservations/", payload, format="json", HTTP_IDEMPOTENCY_KEY="same-key"
    )
    replay = client.post(
        "/api/reservations/", payload, format="json", HTTP_IDEMPOTENCY_KEY="same-key"
    )

    assert first.status_code == replay.status_code == 202
    assert first.data == replay.data
    assert Reservation.objects.count() == 1
    assert IdempotencyRecord.objects.count() == 1
    assert OutboxEvent.objects.count() == 1


def test_same_idempotency_key_with_different_body_returns_conflict(api_client):
    client, sku = api_client
    first = client.post(
        "/api/reservations/",
        {"items": [{"sku": sku.sku_code, "quantity": 2}]},
        format="json",
        HTTP_IDEMPOTENCY_KEY="body-conflict",
    )
    conflict = client.post(
        "/api/reservations/",
        {"items": [{"sku": sku.sku_code, "quantity": 3}]},
        format="json",
        HTTP_IDEMPOTENCY_KEY="body-conflict",
    )

    assert first.status_code == 202
    assert conflict.status_code == 409
    assert conflict.data["error"]["code"] == "KEY_REUSED_WITH_DIFFERENT_REQUEST"
    assert Reservation.objects.count() == 1


def test_reservation_requires_idempotency_key(api_client):
    client, sku = api_client
    response = client.post(
        "/api/reservations/", {"items": [{"sku": sku.sku_code, "quantity": 1}]}, format="json"
    )
    assert response.status_code == 400
    assert response.data["error"]["code"] == "IDEMPOTENCY_KEY_REQUIRED"


def test_unknown_sku_returns_semantic_validation_status(api_client):
    client, _ = api_client
    response = client.post(
        "/api/reservations/",
        {"items": [{"sku": "NOT-IN-CATALOG", "quantity": 1}]},
        format="json",
        HTTP_IDEMPOTENCY_KEY="unknown-sku",
    )
    assert response.status_code == 422
    assert response.data["error"]["code"] == "UNKNOWN_SKU_OR_NODE"


def test_inventory_list_and_detail_are_readable(api_client):
    client, sku = api_client
    inventory_id = Inventory.objects.get(sku=sku).pk

    listing = client.get("/api/inventory/")
    detail = client.get(f"/api/inventory/{inventory_id}/")

    assert listing.status_code == detail.status_code == 200
    assert len(listing.data) == 1
    assert listing.data[0]["sku_code"] == sku.sku_code
    assert detail.data["id"] == inventory_id
