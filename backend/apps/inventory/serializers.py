"""Read-only serializers for inventory inspection endpoints."""
from rest_framework import serializers

from apps.inventory.models import Inventory


class InventorySerializer(serializers.ModelSerializer):
    fulfilment_node_id = serializers.IntegerField(read_only=True)
    fulfilment_node_code = serializers.CharField(source="fulfilment_node.code", read_only=True)
    fulfilment_node_name = serializers.CharField(source="fulfilment_node.name", read_only=True)
    node_type = serializers.CharField(source="fulfilment_node.node_type", read_only=True)
    sku_code = serializers.CharField(source="sku.sku_code", read_only=True)
    sku_name = serializers.CharField(source="sku.name", read_only=True)

    class Meta:
        model = Inventory
        fields = [
            "id", "fulfilment_node_id", "fulfilment_node_code", "fulfilment_node_name",
            "node_type", "sku_code", "sku_name", "initial_qty", "sold_qty", "reserved_qty",
            "available_qty", "safety_stock_qty", "version", "updated_at",
        ]
        read_only_fields = fields
