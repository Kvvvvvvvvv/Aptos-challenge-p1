"""Customer-facing persisted explanation for an order's allocation."""
from rest_framework import status
from rest_framework.generics import GenericAPIView
from rest_framework.response import Response
from django.core.exceptions import ObjectDoesNotExist

from apps.orders.models import CustomerOrder


class OrderAllocationExplanationView(GenericAPIView):
    authentication_classes = []
    permission_classes = []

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
