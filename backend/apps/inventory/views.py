"""Read-only inventory endpoints."""
from rest_framework.generics import ListAPIView, RetrieveAPIView

from apps.inventory.models import Inventory
from apps.inventory.serializers import InventorySerializer


class InventoryListView(ListAPIView):
    serializer_class = InventorySerializer

    def get_queryset(self):
        queryset = Inventory.objects.select_related("fulfilment_node", "sku")
        sku_code = self.request.query_params.get("sku_code")
        node_code = self.request.query_params.get("fulfilment_node_code")
        if sku_code:
            queryset = queryset.filter(sku__sku_code=sku_code)
        if node_code:
            queryset = queryset.filter(fulfilment_node__code=node_code)
        return queryset.order_by(
            "fulfilment_node_id", "sku__sku_code", "pk"
        )


class InventoryDetailView(RetrieveAPIView):
    serializer_class = InventorySerializer
    queryset = Inventory.objects.select_related("fulfilment_node", "sku")
