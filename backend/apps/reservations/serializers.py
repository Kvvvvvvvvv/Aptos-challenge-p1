"""Input and public read serializers for reservation endpoints."""
from collections import defaultdict
from math import ceil

from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from apps.inventory.models import FulfilmentNode, SKU
from apps.reservations.models import Reservation, ReservationItem


class ReservationItemInputSerializer(serializers.Serializer):
    sku_code = serializers.CharField(max_length=80)
    quantity = serializers.IntegerField(min_value=1)


class FulfilmentPreferencesSerializer(serializers.Serializer):
    node_ids = serializers.ListField(
        child=serializers.IntegerField(min_value=1), required=False, allow_empty=False
    )

    def validate_node_ids(self, value):
        if len(value) != len(set(value)):
            raise serializers.ValidationError("Node ids must be unique.")
        active = set(
            FulfilmentNode.objects.filter(pk__in=value, is_active=True).values_list("pk", flat=True)
        )
        unknown = sorted(set(value) - active)
        if unknown:
            raise serializers.ValidationError(
                f"Unknown or inactive node ids: {unknown}.", code="unknown_node"
            )
        return sorted(value)


class CustomerLocationSerializer(serializers.Serializer):
    latitude = serializers.DecimalField(max_digits=9, decimal_places=6, min_value=-90, max_value=90)
    longitude = serializers.DecimalField(max_digits=9, decimal_places=6, min_value=-180, max_value=180)


class ReservationCreateSerializer(serializers.Serializer):
    customer_id = serializers.CharField(max_length=128, allow_blank=False)
    items = ReservationItemInputSerializer(many=True, allow_empty=False)
    fulfilment_preferences = FulfilmentPreferencesSerializer(required=False)
    customer_location = CustomerLocationSerializer(required=False)

    def validate_items(self, value):
        quantities: dict[str, int] = defaultdict(int)
        for item in value:
            quantities[item["sku_code"]] += item["quantity"]
        skus = {
            sku.sku_code: sku
            for sku in SKU.objects.filter(sku_code__in=quantities, is_active=True)
        }
        missing = sorted(set(quantities) - set(skus))
        if missing:
            raise serializers.ValidationError(
                f"Unknown or inactive SKUs: {missing}.", code="unknown_sku"
            )
        return [
            {"sku": skus[code], "quantity": quantity}
            for code, quantity in sorted(quantities.items())
        ]

    def validate(self, attrs):
        attrs["fulfilment_preferences"] = attrs.get("fulfilment_preferences", {})
        return attrs


class ReservationAllocationReadSerializer(serializers.Serializer):
    fulfilment_node_id = serializers.IntegerField()
    fulfilment_node_code = serializers.CharField()
    quantity = serializers.IntegerField()


class ReservationItemReadSerializer(serializers.ModelSerializer):
    sku_code = serializers.CharField(source="sku.sku_code", read_only=True)
    quantity = serializers.IntegerField(source="requested_quantity", read_only=True)
    allocations = serializers.SerializerMethodField()

    class Meta:
        model = ReservationItem
        fields = ["sku_code", "quantity", "allocations"]

    @extend_schema_field(ReservationAllocationReadSerializer(many=True))
    def get_allocations(self, obj):
        return [
            {
                "fulfilment_node_id": row.inventory.fulfilment_node_id,
                "fulfilment_node_code": row.inventory.fulfilment_node.code,
                "quantity": row.allocated_quantity,
            }
            for row in obj.allocations.select_related(
                "inventory", "inventory__fulfilment_node"
            ).order_by("inventory__fulfilment_node_id", "inventory_id")
        ]


class ReservationReadSerializer(serializers.ModelSerializer):
    remaining_hold_seconds = serializers.SerializerMethodField()
    items = ReservationItemReadSerializer(many=True, read_only=True)

    class Meta:
        model = Reservation
        fields = [
            "id", "customer_id", "status", "created_at", "held_at", "expires_at",
            "remaining_hold_seconds", "items",
        ]

    @extend_schema_field(serializers.IntegerField(allow_null=True))
    def get_remaining_hold_seconds(self, obj):
        if obj.status != Reservation.Status.ACTIVE or not obj.expires_at:
            return None
        now = self.context.get("db_now")
        if now is None:
            from django.utils import timezone

            now = timezone.now()
        return max(0, ceil((obj.expires_at - now).total_seconds()))
