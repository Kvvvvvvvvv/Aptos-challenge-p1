"""Input and read serializers for reservation endpoints."""
from collections import defaultdict

from rest_framework import serializers
from drf_spectacular.utils import extend_schema_field

from apps.inventory.models import FulfilmentNode, SKU
from apps.reservations.models import Reservation, ReservationItem


class ReservationItemInputSerializer(serializers.Serializer):
    sku = serializers.CharField(max_length=80)
    quantity = serializers.IntegerField(min_value=1)


class FulfilmentPreferencesSerializer(serializers.Serializer):
    node_ids = serializers.ListField(
        child=serializers.IntegerField(min_value=1), required=False, allow_empty=False
    )

    def validate_node_ids(self, value):
        if len(value) != len(set(value)):
            raise serializers.ValidationError("Node ids must be unique.")
        active = set(FulfilmentNode.objects.filter(pk__in=value, is_active=True).values_list("pk", flat=True))
        unknown = sorted(set(value) - active)
        if unknown:
            raise serializers.ValidationError(f"Unknown or inactive node ids: {unknown}.", code="unknown_node")
        return sorted(value)


class ReservationCreateSerializer(serializers.Serializer):
    customer_ref = serializers.CharField(max_length=128, required=False, allow_blank=False)
    items = ReservationItemInputSerializer(many=True, allow_empty=False)
    fulfilment_preferences = FulfilmentPreferencesSerializer(required=False)

    def validate_items(self, value):
        quantities: dict[str, int] = defaultdict(int)
        for item in value:
            quantities[item["sku"]] += item["quantity"]
        skus = {
            sku.sku_code: sku
            for sku in SKU.objects.filter(sku_code__in=quantities, is_active=True)
        }
        missing = sorted(set(quantities) - set(skus))
        if missing:
            raise serializers.ValidationError(f"Unknown or inactive SKUs: {missing}.", code="unknown_sku")
        return [
            {"sku": skus[code], "quantity": quantity}
            for code, quantity in sorted(quantities.items())
        ]

    def validate(self, attrs):
        attrs["fulfilment_preferences"] = attrs.get("fulfilment_preferences", {})
        return attrs


class ReservationItemReadSerializer(serializers.ModelSerializer):
    sku = serializers.CharField(source="sku.sku_code", read_only=True)
    quantity = serializers.IntegerField(source="requested_quantity", read_only=True)
    allocations = serializers.SerializerMethodField()

    class Meta:
        model = ReservationItem
        fields = ["sku", "quantity", "unit_price_minor", "currency", "allocations"]

    @extend_schema_field(
        serializers.ListField(child=serializers.DictField(child=serializers.IntegerField()))
    )
    def get_allocations(self, obj):
        return [
            {
                "inventory_id": row.inventory_id,
                "fulfilment_node_id": row.inventory.fulfilment_node_id,
                "quantity": row.allocated_quantity,
            }
            for row in obj.allocations.select_related("inventory").order_by(
                "inventory__fulfilment_node_id", "inventory_id"
            )
        ]


class ReservationReadSerializer(serializers.ModelSerializer):
    customer_ref = serializers.CharField(source="customer_id", read_only=True, allow_null=True)
    items = ReservationItemReadSerializer(many=True, read_only=True)

    class Meta:
        model = Reservation
        fields = [
            "id", "customer_ref", "status", "failure_code", "created_at", "held_at",
            "expires_at", "confirmed_at", "cancelled_at", "expired_at", "items",
        ]
