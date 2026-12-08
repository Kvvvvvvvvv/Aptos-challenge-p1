"""Minimal inventory reservation API."""
import hashlib
import json
from datetime import timedelta
from uuid import uuid4

from django.db import IntegrityError, transaction
from django.db.models.functions import Now
from django.utils import timezone
from rest_framework import status
from rest_framework.response import Response
from rest_framework.generics import GenericAPIView, RetrieveAPIView

from apps.idempotency.models import IdempotencyRecord, OutboxEvent
from apps.reservations.models import Reservation, ReservationItem
from apps.reservations.serializers import ReservationCreateSerializer, ReservationReadSerializer


def _error(code, message, http_status, details=None):
    return Response(
        {"error": {"code": code, "message": message, "request_id": str(uuid4()), "details": details or {}}},
        status=http_status,
    )


def _has_error_code(details, *codes):
    if getattr(details, "code", None) in codes:
        return True
    if isinstance(details, dict):
        return any(_has_error_code(value, *codes) for value in details.values())
    if isinstance(details, (list, tuple)):
        return any(_has_error_code(value, *codes) for value in details)
    return False


def _client_id(request):
    if getattr(request.user, "is_authenticated", False):
        return str(request.user.pk)
    return request.headers.get("X-Client-ID", "anonymous")[:160]


class ReservationCreateView(GenericAPIView):
    serializer_class = ReservationCreateSerializer

    def post(self, request):
        key = request.headers.get("Idempotency-Key", "").strip()
        if not key or len(key) > 255:
            return _error(
                "IDEMPOTENCY_KEY_REQUIRED",
                "Provide an Idempotency-Key between 1 and 255 characters.",
                status.HTTP_400_BAD_REQUEST,
            )

        serializer = self.get_serializer(data=request.data)
        if not serializer.is_valid():
            semantic_error = _has_error_code(serializer.errors, "unknown_sku", "unknown_node")
            return _error(
                "UNKNOWN_SKU_OR_NODE" if semantic_error else "INVALID_REQUEST",
                "The reservation request is invalid.",
                status.HTTP_422_UNPROCESSABLE_ENTITY if semantic_error else status.HTTP_400_BAD_REQUEST,
                serializer.errors,
            )
        values = serializer.validated_data
        canonical = {
            "customer_ref": values.get("customer_ref"),
            "items": [
                {"sku": item["sku"].sku_code, "quantity": item["quantity"]}
                for item in values["items"]
            ],
            "fulfilment_preferences": values["fulfilment_preferences"],
        }
        request_hash = hashlib.sha256(
            json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        scope = {
            "client_id": _client_id(request),
            "method": request.method.upper(),
            "request_path": request.path[:240],
            "idempotency_key": key,
        }

        with transaction.atomic():
            try:
                with transaction.atomic():
                    record = IdempotencyRecord.objects.create(
                        **scope,
                        request_hash=request_hash,
                        expires_at=timezone.now() + timedelta(days=1),
                    )
            except IntegrityError:
                record = IdempotencyRecord.objects.select_for_update().get(**scope)
                if record.request_hash != request_hash:
                    return _error(
                        "KEY_REUSED_WITH_DIFFERENT_REQUEST",
                        "This idempotency key was already used with a different request.",
                        status.HTTP_409_CONFLICT,
                    )
                if record.response_status is None or record.response_body is None:
                    return _error(
                        "OPERATION_IN_PROGRESS",
                        "The original operation is still being recorded; retry with the same key.",
                        status.HTTP_202_ACCEPTED,
                        {"operation_id": str(record.operation_ref) if record.operation_ref else None},
                    )
                return Response(record.response_body, status=record.response_status)

            reservation = Reservation.objects.create(
                customer_id=values.get("customer_ref"),
                idempotency_record=record,
            )
            ReservationItem.objects.bulk_create(
                [
                    ReservationItem(
                        reservation=reservation,
                        sku=item["sku"],
                        requested_quantity=item["quantity"],
                        unit_price_minor=item["sku"].unit_price_minor,
                        currency=item["sku"].currency,
                    )
                    for item in values["items"]
                ]
            )
            body = {
                "id": str(reservation.pk),
                "status": Reservation.Status.PENDING,
                "status_url": f"/api/reservations/{reservation.pk}/",
            }
            record.operation_ref = reservation.pk
            record.response_status = status.HTTP_202_ACCEPTED
            record.response_body = body
            record.save(update_fields=["operation_ref", "response_status", "response_body", "updated_at"])
            OutboxEvent.objects.create(
                task_name="apps.reservations.tasks.create_reservation_hold",
                aggregate_type="reservation",
                aggregate_id=reservation.pk,
                payload={"preferred_node_ids": values["fulfilment_preferences"].get("node_ids")},
                available_at=Now(),
            )

        return Response(body, status=status.HTTP_202_ACCEPTED)


class ReservationDetailView(RetrieveAPIView):
    serializer_class = ReservationReadSerializer
    queryset = Reservation.objects.prefetch_related("items__sku", "items__allocations__inventory")

    def retrieve(self, request, *args, **kwargs):
        reservation = self.get_object()
        data = self.get_serializer(reservation).data
        if reservation.status == Reservation.Status.ACTIVE and reservation.expires_at:
            db_now = Reservation.objects.filter(pk=reservation.pk).annotate(db_now=Now()).values_list(
                "db_now", flat=True
            ).get()
            if reservation.expires_at <= db_now:
                data["status"] = Reservation.Status.EXPIRED
        return Response(data)
