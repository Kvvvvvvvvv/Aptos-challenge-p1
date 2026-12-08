"""Checkout API endpoints for starting and reading persisted sagas."""
from decimal import Decimal
from uuid import uuid4

from django.db import transaction
from django.db.models.functions import Now
from rest_framework import serializers, status
from rest_framework.generics import GenericAPIView
from rest_framework.response import Response
from drf_spectacular.utils import extend_schema

from apps.checkout.models import CheckoutEvent, CheckoutSaga
from apps.checkout.services import enqueue_saga, record_checkout_event
from apps.idempotency.models import IdempotencyRecord
from apps.idempotency.services import IdempotencyKeyConflict, claim_idempotency, store_response
from apps.inventory.services import InvalidReservationState
from apps.payments.models import Payment
from apps.reservations.models import Reservation, ReservationItem
from apps.reservations.services import ReservationExpired, mark_checkout_pending


class CheckoutStartSerializer(serializers.Serializer):
    reservation_id = serializers.UUIDField()


class CheckoutAcceptedSerializer(serializers.Serializer):
    checkout_id = serializers.UUIDField()
    reservation_id = serializers.UUIDField()
    status = serializers.CharField()
    status_url = serializers.CharField()


class CheckoutDetailSerializer(serializers.Serializer):
    checkout_id = serializers.UUIDField()
    reservation_id = serializers.UUIDField()
    status = serializers.CharField()
    payment_status = serializers.CharField()
    order_id = serializers.UUIDField(allow_null=True)
    failure_reason = serializers.CharField(allow_null=True)
    created_at = serializers.DateTimeField()
    updated_at = serializers.DateTimeField()


class APIErrorSerializer(serializers.Serializer):
    code = serializers.CharField()
    message = serializers.CharField()
    request_id = serializers.CharField()
    details = serializers.DictField()


def _error_body(code, message, details=None):
    return {"error": {"code": code, "message": message, "request_id": str(uuid4()), "details": details or {}}}


def _error(code, message, http_status, details=None):
    return Response(_error_body(code, message, details), status=http_status)


def _client_id(request):
    if getattr(request.user, "is_authenticated", False):
        return str(request.user.pk)
    return request.headers.get("X-Client-ID", "")[:160]


def _owns_reservation(request, reservation):
    client_id = _client_id(request)
    return bool(client_id and reservation.customer_id and client_id == reservation.customer_id)


def _checkout_response(saga):
    body = {
        "checkout_id": str(saga.pk),
        "reservation_id": str(saga.reservation_id),
        "status": saga.state,
        "status_url": f"/api/checkout/{saga.pk}/",
    }
    return Response(body, status=status.HTTP_202_ACCEPTED)


class CheckoutStartView(GenericAPIView):
    serializer_class = CheckoutStartSerializer

    @extend_schema(
        request=CheckoutStartSerializer,
        responses={
            202: CheckoutAcceptedSerializer,
            400: APIErrorSerializer,
            403: APIErrorSerializer,
            404: APIErrorSerializer,
            409: APIErrorSerializer,
            410: APIErrorSerializer,
            422: APIErrorSerializer,
        },
    )
    def post(self, request):
        key = request.headers.get("Idempotency-Key", "").strip()
        if not key or len(key) > 255:
            return _error(
                "IDEMPOTENCY_KEY_REQUIRED",
                "Provide an Idempotency-Key between 1 and 255 characters.",
                status.HTTP_400_BAD_REQUEST,
            )
        serializer = CheckoutStartSerializer(data=request.data)
        if not serializer.is_valid():
            return _error("INVALID_REQUEST", "A valid reservation_id is required.", status.HTTP_400_BAD_REQUEST,
                          serializer.errors)
        reservation_id = serializer.validated_data["reservation_id"]
        canonical = {"reservation_id": str(reservation_id)}

        with transaction.atomic():
            try:
                idem, is_new = claim_idempotency(
                    request=request, key=key, canonical_payload=canonical
                )
            except IdempotencyKeyConflict:
                return _error(
                    "KEY_REUSED_WITH_DIFFERENT_REQUEST",
                    "This idempotency key was already used with a different request.",
                    status.HTTP_409_CONFLICT,
                )
            if not is_new:
                if idem.response_status is not None and idem.response_body is not None:
                    return Response(idem.response_body, status=idem.response_status)
                return _checkout_response(CheckoutSaga.objects.get(pk=idem.operation_ref))

            idem.operation_ref = reservation_id
            try:
                reservation = Reservation.objects.select_for_update().get(pk=reservation_id)
            except Reservation.DoesNotExist:
                body = _error_body("RESERVATION_NOT_FOUND", "Reservation not found.")
                store_response(idem, response_status=404, response_body=body,
                               state=IdempotencyRecord.State.FAILED_FINAL)
                return Response(body, status=404)

            if not _owns_reservation(request, reservation):
                body = _error_body(
                    "RESERVATION_NOT_OWNED",
                    "X-Client-ID must match the customer who created the reservation.",
                )
                store_response(idem, response_status=403, response_body=body,
                               state=IdempotencyRecord.State.FAILED_FINAL)
                return Response(body, status=403)

            existing = CheckoutSaga.objects.filter(reservation=reservation).first()
            if existing is not None:
                body = _error_body(
                    "CHECKOUT_ALREADY_STARTED",
                    "This reservation already has a checkout saga.",
                    {"checkout_id": str(existing.pk)},
                )
                store_response(idem, response_status=409, response_body=body,
                               state=IdempotencyRecord.State.FAILED_FINAL)
                return Response(body, status=409)

            if reservation.status != Reservation.Status.ACTIVE:
                body = _error_body(
                    "RESERVATION_NOT_ACTIVE",
                    "Only an active reservation can start checkout.",
                    {"reservation_status": reservation.status},
                )
                store_response(idem, response_status=409, response_body=body,
                               state=IdempotencyRecord.State.FAILED_FINAL)
                return Response(body, status=409)
            db_now = Reservation.objects.filter(pk=reservation.pk).annotate(
                db_now=Now()
            ).values_list("db_now", flat=True).get()
            if reservation.expires_at is None or reservation.expires_at <= db_now:
                body = _error_body("RESERVATION_EXPIRED", "Expired reservations cannot enter checkout.")
                store_response(idem, response_status=410, response_body=body,
                               state=IdempotencyRecord.State.FAILED_FINAL)
                return Response(body, status=410)

            items = list(ReservationItem.objects.filter(reservation=reservation).order_by("sku_id"))
            if not items:
                body = _error_body("RESERVATION_EMPTY", "The reservation contains no items.")
                store_response(idem, response_status=409, response_body=body,
                               state=IdempotencyRecord.State.FAILED_FINAL)
                return Response(body, status=409)
            currencies = {item.currency for item in items}
            if len(currencies) != 1:
                body = _error_body(
                    "MIXED_CURRENCY_NOT_SUPPORTED",
                    "A checkout must contain items priced in one currency.",
                )
                store_response(idem, response_status=422, response_body=body,
                               state=IdempotencyRecord.State.FAILED_FINAL)
                return Response(body, status=422)
            total_minor = sum(item.unit_price_minor * item.requested_quantity for item in items)
            amount = (Decimal(total_minor) / Decimal("100")).quantize(Decimal("0.01"))

            try:
                mark_checkout_pending(reservation.pk)
            except ReservationExpired:
                body = _error_body("RESERVATION_EXPIRED", "Expired reservations cannot enter checkout.")
                store_response(idem, response_status=410, response_body=body,
                               state=IdempotencyRecord.State.FAILED_FINAL)
                return Response(body, status=410)
            except InvalidReservationState:
                body = _error_body("RESERVATION_NOT_ACTIVE", "Only an active reservation can start checkout.")
                store_response(idem, response_status=409, response_body=body,
                               state=IdempotencyRecord.State.FAILED_FINAL)
                return Response(body, status=409)

            saga = CheckoutSaga.objects.create(
                reservation=reservation,
                idempotency_record=idem,
                state=CheckoutSaga.State.STARTED,
            )
            Payment.objects.create(
                saga=saga,
                provider_idempotency_key=f"checkout:{saga.pk}",
                amount=amount,
                currency=next(iter(currencies)),
                status=Payment.Status.PENDING,
            )
            record_checkout_event(saga, CheckoutEvent.EventType.CHECKOUT_STARTED)
            enqueue_saga(saga)
            idem.operation_ref = saga.pk
            body = {
                "checkout_id": str(saga.pk),
                "reservation_id": str(reservation.pk),
                "status": saga.state,
                "status_url": f"/api/checkout/{saga.pk}/",
            }
            store_response(idem, response_status=202, response_body=body,
                           state=IdempotencyRecord.State.COMPLETED)
        return Response(body, status=202)


class CheckoutDetailView(GenericAPIView):
    serializer_class = CheckoutDetailSerializer

    @extend_schema(responses={200: CheckoutDetailSerializer, 403: APIErrorSerializer, 404: APIErrorSerializer})
    def get(self, request, checkout_id):
        saga = CheckoutSaga.objects.select_related("reservation").filter(pk=checkout_id).first()
        if saga is None:
            return _error("CHECKOUT_NOT_FOUND", "Checkout not found.", 404)
        if not _owns_reservation(request, saga.reservation):
            return _error("CHECKOUT_NOT_OWNED", "This checkout belongs to another customer.", 403)
        payment = Payment.objects.get(saga=saga)
        order = getattr(saga, "order", None)
        return Response({
            "checkout_id": str(saga.pk),
            "reservation_id": str(saga.reservation_id),
            "status": saga.state,
            "payment_status": payment.status,
            "order_id": str(order.pk) if order else None,
            "failure_reason": payment.failure_reason or saga.last_error_code,
            "created_at": saga.created_at,
            "updated_at": saga.updated_at,
        })
