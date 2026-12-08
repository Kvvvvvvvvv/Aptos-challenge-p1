import pytest
from rest_framework.test import APIClient
from datetime import timedelta
from uuid import uuid4
from django.utils import timezone

from apps.audit.models import ReservationAuditEvent
from apps.idempotency.models import IdempotencyRecord, OutboxEvent
from apps.inventory.models import FulfilmentNode, Inventory, SKU
from apps.inventory.services import reserve_stock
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
        {"customer_id": "customer-1", "items": [{"sku_code": sku.sku_code, "quantity": 2}]},
        format="json",
        HTTP_IDEMPOTENCY_KEY="create-reservation-1",
    )

    assert response.status_code == 202
    reservation = Reservation.objects.get(pk=response.data["id"])
    assert reservation.status == Reservation.Status.PENDING
    assert reservation.items.get().requested_quantity == 2
    detail = client.get(f"/api/reservations/{reservation.pk}/")
    assert detail.status_code == 200
    assert detail.data["customer_id"] == "customer-1"
    assert detail.data["items"][0]["quantity"] == 2
    assert detail.data["remaining_hold_seconds"] is None
    assert OutboxEvent.objects.get(aggregate_id=reservation.pk).task_name == (
        "apps.reservations.tasks.create_reservation_hold"
    )
    assert reservation.audit_events.get().event_type == ReservationAuditEvent.EventType.CREATED


def test_same_idempotency_key_replays_original_response(api_client):
    client, sku = api_client
    payload = {"customer_id": "customer-1", "items": [{"sku_code": sku.sku_code, "quantity": 2}]}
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
        {"customer_id": "customer-1", "items": [{"sku_code": sku.sku_code, "quantity": 2}]},
        format="json",
        HTTP_IDEMPOTENCY_KEY="body-conflict",
    )
    conflict = client.post(
        "/api/reservations/",
        {"customer_id": "customer-1", "items": [{"sku_code": sku.sku_code, "quantity": 3}]},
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
        "/api/reservations/", {"customer_id": "customer-1", "items": [{"sku_code": sku.sku_code, "quantity": 1}]}, format="json"
    )
    assert response.status_code == 400
    assert response.data["error"]["code"] == "IDEMPOTENCY_KEY_REQUIRED"


def test_unknown_sku_returns_semantic_validation_status(api_client):
    client, _ = api_client
    response = client.post(
        "/api/reservations/",
        {"customer_id": "customer-1", "items": [{"sku_code": "NOT-IN-CATALOG", "quantity": 1}]},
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


def test_reservation_list_filters_and_paginates(api_client):
    client, sku = api_client
    for index in range(3):
        response = client.post(
            "/api/reservations/",
            {"customer_id": f"customer-{index % 2}", "items": [{"sku_code": sku.sku_code, "quantity": 1}]},
            format="json",
            HTTP_IDEMPOTENCY_KEY=f"list-{index}",
        )
        assert response.status_code == 202
    listing = client.get("/api/reservations/?customer_id=customer-1&page_size=1&ordering=created_at")
    assert listing.status_code == 200
    assert listing.data["count"] == 1
    assert len(listing.data["results"]) == 1
    assert listing.data["results"][0]["customer_id"] == "customer-1"


def test_active_detail_reports_remaining_hold_time(api_client):
    client, sku = api_client
    create = client.post(
        "/api/reservations/",
        {"customer_id": "customer-active", "items": [{"sku_code": sku.sku_code, "quantity": 2}]},
        format="json",
        HTTP_IDEMPOTENCY_KEY="active-detail",
    )
    reservation = Reservation.objects.get(pk=create.data["id"])
    reserve_stock(reservation)
    detail = client.get(f"/api/reservations/{reservation.pk}/")
    assert detail.status_code == 200
    assert detail.data["status"] == Reservation.Status.ACTIVE
    assert 0 < detail.data["remaining_hold_seconds"] <= 300
    assert detail.data["items"][0]["allocations"][0]["fulfilment_node_code"] == "API-WH"


def test_cancel_releases_stock_and_replays_idempotently(api_client):
    client, sku = api_client
    create = client.post(
        "/api/reservations/",
        {"customer_id": "cancel-customer", "items": [{"sku_code": sku.sku_code, "quantity": 2}]},
        format="json",
        HTTP_IDEMPOTENCY_KEY="cancel-create",
    )
    reservation = Reservation.objects.get(pk=create.data["id"])
    reserve_stock(reservation)
    inventory = Inventory.objects.get(sku=sku)

    first = client.post(
        f"/api/reservations/{reservation.pk}/cancel/",
        {}, format="json", HTTP_IDEMPOTENCY_KEY="cancel-key",
    )
    replay = client.post(
        f"/api/reservations/{reservation.pk}/cancel/",
        {}, format="json", HTTP_IDEMPOTENCY_KEY="cancel-key",
    )
    assert first.status_code == replay.status_code == 200
    assert first.data == replay.data == {"id": str(reservation.pk), "status": Reservation.Status.CANCELLED}
    inventory.refresh_from_db()
    assert (inventory.available_qty, inventory.reserved_qty) == (10, 0)
    assert inventory.movements.filter(movement_type="RELEASE").count() == 1
    assert reservation.audit_events.filter(event_type=ReservationAuditEvent.EventType.CANCELLED).count() == 1


def test_expired_reservation_cannot_be_cancelled(api_client):
    client, sku = api_client
    create = client.post(
        "/api/reservations/",
        {"customer_id": "expired-customer", "items": [{"sku_code": sku.sku_code, "quantity": 1}]},
        format="json",
        HTTP_IDEMPOTENCY_KEY="expired-create",
    )
    reservation = Reservation.objects.get(pk=create.data["id"])
    reserve_stock(reservation)
    past_held_at = timezone.now() - timedelta(minutes=6)
    Reservation.objects.filter(pk=reservation.pk).update(
        held_at=past_held_at, expires_at=past_held_at + timedelta(minutes=5)
    )
    response = client.post(
        f"/api/reservations/{reservation.pk}/cancel/",
        {}, format="json", HTTP_IDEMPOTENCY_KEY="expired-cancel",
    )
    assert response.status_code == 410
    assert response.data["error"]["code"] == "RESERVATION_EXPIRED"
    assert Inventory.objects.get(sku=sku).reserved_qty == 1
