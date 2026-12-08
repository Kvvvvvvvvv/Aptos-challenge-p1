"""Reservation lifecycle API views."""
from datetime import datetime, time, timedelta
from uuid import uuid4

from django.db import transaction
from django.db.models.functions import Now
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime
from rest_framework import serializers, status
from rest_framework.generics import GenericAPIView, RetrieveAPIView
from rest_framework.mixins import ListModelMixin
from rest_framework.pagination import PageNumberPagination
from rest_framework.response import Response
from drf_spectacular.utils import extend_schema

from apps.audit.models import ReservationAuditEvent
from apps.audit.services import record_reservation_event
from apps.idempotency.models import IdempotencyRecord, OutboxEvent
from apps.idempotency.services import (
    IdempotencyKeyConflict,
    claim_idempotency,
    store_response,
)
from apps.inventory.services import InvalidReservationState
from apps.reservations.models import Reservation, ReservationItem
from apps.reservations.serializers import (
    ReservationCreateSerializer,
    ReservationReadSerializer,
)
from apps.reservations.services import ReservationExpired, cancel_reservation


def _error_body(code, message, details=None):
    return {"error": {"code": code, "message": message, "request_id": str(uuid4()), "details": details or {}}}


def _error(code, message, http_status, details=None):
    return Response(_error_body(code, message, details), status=http_status)


def _has_error_code(details, *codes):
    if getattr(details, "code", None) in codes:
        return True
    if isinstance(details, dict):
        return any(_has_error_code(value, *codes) for value in details.values())
    if isinstance(details, (list, tuple)):
        return any(_has_error_code(value, *codes) for value in details)
    return False


def _accepted_response(record):
    if record.response_status is not None and record.response_body is not None:
        return Response(record.response_body, status=record.response_status)
    body = {
        "id": str(record.operation_ref) if record.operation_ref else None,
        "status": "PENDING",
        "status_url": f"/api/reservations/{record.operation_ref}/" if record.operation_ref else None,
    }
    return Response(body, status=status.HTTP_202_ACCEPTED)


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
            "customer_id": values["customer_id"],
            "items": [
                {"sku_code": item["sku"].sku_code, "quantity": item["quantity"]}
                for item in values["items"]
            ],
            "fulfilment_preferences": values["fulfilment_preferences"],
            "customer_location": ({k: str(v) for k, v in values["customer_location"].items()}
                                  if values.get("customer_location") else None),
        }

        with transaction.atomic():
            try:
                record, is_new = claim_idempotency(
                    request=request, key=key, canonical_payload=canonical
                )
            except IdempotencyKeyConflict:
                return _error(
                    "KEY_REUSED_WITH_DIFFERENT_REQUEST",
                    "This idempotency key was already used with a different request.",
                    status.HTTP_409_CONFLICT,
                )
            if not is_new:
                return _accepted_response(record)

            reservation = Reservation.objects.create(
                customer_id=values["customer_id"],
                customer_latitude=(values.get("customer_location") or {}).get("latitude"),
                customer_longitude=(values.get("customer_location") or {}).get("longitude"),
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
            store_response(
                record,
                response_status=status.HTTP_202_ACCEPTED,
                response_body=body,
                state=IdempotencyRecord.State.PROCESSING,
            )
            record_reservation_event(
                reservation,
                ReservationAuditEvent.EventType.CREATED,
                record.pk,
                metadata={"item_count": len(values["items"])},
            )
            OutboxEvent.objects.create(
                task_name="apps.reservations.tasks.create_reservation_hold",
                aggregate_type="reservation",
                aggregate_id=reservation.pk,
                payload={"preferred_node_ids": values["fulfilment_preferences"].get("node_ids")},
                available_at=Now(),
            )

        return Response(body, status=status.HTTP_202_ACCEPTED)


class ReservationReadMixin:
    def get_reservation(self):
        return self.get_queryset().get(pk=self.kwargs["pk"])

    def serialize_reservation(self, reservation):
        db_now = Reservation.objects.filter(pk=reservation.pk).annotate(db_now=Now()).values_list(
            "db_now", flat=True
        ).get()
        serializer = ReservationReadSerializer(
            reservation,
            context={**self.get_serializer_context(), "db_now": db_now},
        )
        return serializer.data


class ReservationDetailView(ReservationReadMixin, RetrieveAPIView):
    serializer_class = ReservationReadSerializer
    queryset = Reservation.objects.prefetch_related(
        "items__sku", "items__allocations__inventory__fulfilment_node"
    )

    def retrieve(self, request, *args, **kwargs):
        reservation = self.get_object()
        return Response(self.serialize_reservation(reservation))


class ReservationPagination(PageNumberPagination):
    page_size = 25
    page_size_query_param = "page_size"
    max_page_size = 100


def _parse_date_filter(raw, *, upper_bound=False):
    parsed_datetime = parse_datetime(raw)
    if parsed_datetime is not None:
        if timezone.is_naive(parsed_datetime):
            parsed_datetime = timezone.make_aware(parsed_datetime, timezone.get_current_timezone())
        return ("created_at__lte" if upper_bound else "created_at__gte"), parsed_datetime
    parsed_date = parse_date(raw)
    if parsed_date is None:
        raise ValueError("Use an ISO date or ISO-8601 datetime.")
    start = timezone.make_aware(datetime.combine(parsed_date, time.min), timezone.get_current_timezone())
    if upper_bound:
        return "created_at__lt", start + timedelta(days=1)
    return "created_at__gte", start


class ReservationSummarySerializer(serializers.ModelSerializer):
    class Meta:
        model = Reservation
        fields = ["id", "customer_id", "status", "created_at", "held_at", "expires_at", "updated_at"]


class CancelRequestSerializer(serializers.Serializer):
    """Cancellation accepts an empty JSON object."""


class CancelResponseSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    status = serializers.CharField()


class ReservationCollectionView(ReservationCreateView, ListModelMixin):
    pagination_class = ReservationPagination

    def get_serializer_class(self):
        if self.request.method == "GET":
            return ReservationSummarySerializer
        return ReservationCreateSerializer

    def get(self, request, *args, **kwargs):
        return self.list(request, *args, **kwargs)

    def list(self, request, *args, **kwargs):
        status_filter = request.query_params.get("status")
        if status_filter and status_filter not in Reservation.Status.values:
            return _error(
                "INVALID_STATUS_FILTER", "The status filter is invalid.", status.HTTP_400_BAD_REQUEST
            )
        ordering = request.query_params.get("ordering", "-created_at")
        if ordering not in {"created_at", "-created_at", "expires_at", "-expires_at", "status", "-status"}:
            return _error(
                "INVALID_ORDERING", "The requested ordering is not supported.", status.HTTP_400_BAD_REQUEST
            )
        try:
            self._date_filters = [
                _parse_date_filter(value, upper_bound=upper)
                for value, upper in (
                    (request.query_params.get("created_after"), False),
                    (request.query_params.get("created_before"), True),
                )
                if value
            ]
        except ValueError as exc:
            return _error("INVALID_DATE_FILTER", str(exc), status.HTTP_400_BAD_REQUEST)
        self._status_filter = status_filter
        self._customer_filter = request.query_params.get("customer_id")
        self._ordering = ordering
        return super().list(request, *args, **kwargs)

    def get_queryset(self):
        queryset = Reservation.objects.all()
        if getattr(self, "_status_filter", None):
            queryset = queryset.filter(status=self._status_filter)
        if getattr(self, "_customer_filter", None):
            queryset = queryset.filter(customer_id=self._customer_filter)
        for key, value in getattr(self, "_date_filters", []):
            queryset = queryset.filter(**{key: value})
        ordering = getattr(self, "_ordering", "-created_at")
        return queryset.order_by(ordering, "pk")


class ReservationCancelView(GenericAPIView):
    serializer_class = CancelRequestSerializer

    @extend_schema(request=CancelRequestSerializer, responses={200: CancelResponseSerializer})
    def post(self, request, pk):
        key = request.headers.get("Idempotency-Key", "").strip()
        if not key or len(key) > 255:
            return _error(
                "IDEMPOTENCY_KEY_REQUIRED",
                "Provide an Idempotency-Key between 1 and 255 characters.",
                status.HTTP_400_BAD_REQUEST,
            )
        if request.data not in (None, {}, []):
            return _error(
                "INVALID_REQUEST", "Cancellation does not accept a request body.", status.HTTP_400_BAD_REQUEST
            )
        canonical = {"reservation_id": str(pk), "body": {}}
        with transaction.atomic():
            try:
                record, is_new = claim_idempotency(
                    request=request, key=key, canonical_payload=canonical
                )
            except IdempotencyKeyConflict:
                return _error(
                    "KEY_REUSED_WITH_DIFFERENT_REQUEST",
                    "This idempotency key was already used with a different request.",
                    status.HTTP_409_CONFLICT,
                )
            if not is_new:
                if record.response_status is not None and record.response_body is not None:
                    return Response(record.response_body, status=record.response_status)
                return _accepted_response(record)

            record.operation_ref = pk
            try:
                cancel_reservation(pk, operation_ref=record.pk)
            except Reservation.DoesNotExist:
                body = _error_body("RESERVATION_NOT_FOUND", "Reservation not found.")
                store_response(
                    record,
                    response_status=status.HTTP_404_NOT_FOUND,
                    response_body=body,
                    state=IdempotencyRecord.State.FAILED_FINAL,
                )
                return Response(body, status=status.HTTP_404_NOT_FOUND)
            except ReservationExpired:
                body = _error_body("RESERVATION_EXPIRED", "Expired reservations cannot be cancelled.")
                store_response(
                    record,
                    response_status=status.HTTP_410_GONE,
                    response_body=body,
                    state=IdempotencyRecord.State.FAILED_FINAL,
                )
                return Response(body, status=status.HTTP_410_GONE)
            except InvalidReservationState:
                body = _error_body(
                    "RESERVATION_NOT_CANCELLABLE", "Only active reservations can be cancelled."
                )
                store_response(
                    record,
                    response_status=status.HTTP_409_CONFLICT,
                    response_body=body,
                    state=IdempotencyRecord.State.FAILED_FINAL,
                )
                return Response(body, status=status.HTTP_409_CONFLICT)

            reservation = Reservation.objects.get(pk=pk)
            body = {"id": str(reservation.pk), "status": reservation.status}
            store_response(record, response_status=status.HTTP_200_OK, response_body=body)
            return Response(body, status=status.HTTP_200_OK)
