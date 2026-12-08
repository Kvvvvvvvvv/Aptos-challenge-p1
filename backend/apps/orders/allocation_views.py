"""Customer-facing persisted explanation for an order's allocation."""
from rest_framework import status
from rest_framework.generics import GenericAPIView
from rest_framework.response import Response
from django.core.exceptions import ObjectDoesNotExist
from drf_spectacular.utils import OpenApiResponse, extend_schema
from rest_framework import serializers

from apps.orders.models import CustomerOrder


class AllocationExplanationSerializer(serializers.Serializer):
    selected_nodes = serializers.ListField(child=serializers.DictField())
    allocations = serializers.ListField(child=serializers.DictField())
    shipment_count = serializers.IntegerField()
    total_distance_km = serializers.FloatField(allow_null=True)
    algorithm_used = serializers.CharField()
    optimality_proven = serializers.BooleanField()
    shipment_count_optimality_proven = serializers.BooleanField()
    explored_states = serializers.IntegerField()
    search_termination_reason = serializers.CharField()
    fallback_to_greedy = serializers.BooleanField()
    elapsed_ms = serializers.FloatField()
    distance_metric = serializers.CharField()
    greedy_baseline = serializers.DictField()
    comparison = serializers.DictField()
    explanations = serializers.ListField(child=serializers.DictField())
    summary = serializers.CharField()


class AllocationExplanationErrorSerializer(serializers.Serializer):
    error = serializers.CharField()


class OrderAllocationExplanationView(GenericAPIView):
    authentication_classes = []
    permission_classes = []
    serializer_class = AllocationExplanationSerializer

    @extend_schema(responses={
        200: AllocationExplanationSerializer,
        404: OpenApiResponse(response=AllocationExplanationErrorSerializer),
    })
    def get(self, request, order_id):
        order = CustomerOrder.objects.select_related("reservation").filter(pk=order_id).first()
        if order is None:
            return Response({"error": "Order not found."}, status=status.HTTP_404_NOT_FOUND)
        client_id = request.headers.get("X-Client-ID") or getattr(request.user, "pk", None)
        if not client_id or str(client_id) != order.customer_id:
            return Response({"error": "Order not found."}, status=status.HTTP_404_NOT_FOUND)
        try:
            plan = order.reservation.allocation_plan
        except ObjectDoesNotExist:
            return Response({"error": "Allocation explanation is unavailable."}, status=status.HTTP_404_NOT_FOUND)
        return Response(plan.explanation)
