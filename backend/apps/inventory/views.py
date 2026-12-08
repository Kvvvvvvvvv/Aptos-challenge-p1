"""Read-only inventory endpoints."""
from rest_framework.generics import ListAPIView, RetrieveAPIView

from apps.inventory.models import Inventory
from apps.inventory.serializers import InventorySerializer


class InventoryListView(ListAPIView):
    serializer_class = InventorySerializer

    def get_queryset(self):
        return Inventory.objects.select_related("fulfilment_node", "sku").order_by(
            "fulfilment_node_id", "sku__sku_code", "pk"
        )


class InventoryDetailView(RetrieveAPIView):
    serializer_class = InventorySerializer
    queryset = Inventory.objects.select_related("fulfilment_node", "sku")
