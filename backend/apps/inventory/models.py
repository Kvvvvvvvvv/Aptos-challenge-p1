"""Authoritative stock and fulfilment reference models."""
from django.db import models
from django.db.models import F, Q


class FulfilmentNode(models.Model):
    class NodeType(models.TextChoices):
        WAREHOUSE = "WAREHOUSE", "Warehouse"
        STORE = "STORE", "Store backroom"

    code = models.CharField(max_length=64, unique=True)
    name = models.CharField(max_length=200)
    node_type = models.CharField(max_length=16, choices=NodeType.choices)
    latitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    longitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "fulfilment_node"
        constraints = [
            models.CheckConstraint(
                condition=(
                    Q(latitude__isnull=True, longitude__isnull=True)
                    | Q(latitude__isnull=False, longitude__isnull=False)
                ),
                name="node_coordinates_pair",
            ),
            models.CheckConstraint(
                condition=Q(latitude__isnull=True) | Q(latitude__gte=-90, latitude__lte=90),
                name="node_latitude_range",
            ),
            models.CheckConstraint(
                condition=Q(longitude__isnull=True) | Q(longitude__gte=-180, longitude__lte=180),
                name="node_longitude_range",
            ),
        ]
        ordering = ["code"]

    def __str__(self) -> str:
        return f"{self.code} ({self.get_node_type_display()})"


class SKU(models.Model):
    # The architecture schema uses the product code as its stable key; it is
    # unique by being the primary key and remains compatible with stock rows.
    sku_code = models.CharField(max_length=80, primary_key=True)
    name = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    is_active = models.BooleanField(default=True)
    unit_price_minor = models.BigIntegerField(default=0)
    currency = models.CharField(max_length=3, default="USD")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "sku_catalog"
        ordering = ["sku_code"]
        constraints = [
            models.CheckConstraint(condition=Q(unit_price_minor__gte=0), name="sku_price_nonnegative"),
        ]

    def __str__(self) -> str:
        return self.sku_code


class Inventory(models.Model):
    fulfilment_node = models.ForeignKey(
        FulfilmentNode, on_delete=models.PROTECT, related_name="inventory_rows"
    )
    sku = models.ForeignKey(SKU, on_delete=models.PROTECT, related_name="inventory_rows")
    initial_qty = models.BigIntegerField(default=0)
    sold_qty = models.BigIntegerField(default=0)
    reserved_qty = models.BigIntegerField(default=0)
    available_qty = models.BigIntegerField(default=0)
    safety_stock_qty = models.BigIntegerField(default=0)
    version = models.BigIntegerField(default=0)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "inventory"
        constraints = [
            models.UniqueConstraint(
                fields=["fulfilment_node", "sku"], name="inventory_node_sku_unique"
            ),
            models.CheckConstraint(condition=Q(initial_qty__gte=0), name="inventory_initial_nonnegative"),
            models.CheckConstraint(condition=Q(sold_qty__gte=0), name="inventory_sold_nonnegative"),
            models.CheckConstraint(condition=Q(reserved_qty__gte=0), name="inventory_reserved_nonnegative"),
            models.CheckConstraint(condition=Q(available_qty__gte=0), name="inventory_available_nonnegative"),
            models.CheckConstraint(condition=Q(safety_stock_qty__gte=0), name="inventory_safety_nonnegative"),
            models.CheckConstraint(
                condition=Q(safety_stock_qty__lte=F("available_qty")),
                name="inventory_safety_lte_available",
            ),
            models.CheckConstraint(
                condition=Q(sold_qty=F("initial_qty") - F("reserved_qty") - F("available_qty")),
                name="inventory_quantity_balance",
            ),
            models.CheckConstraint(condition=Q(version__gte=0), name="inventory_version_nonnegative"),
        ]
        indexes = [models.Index(fields=["sku", "fulfilment_node"], name="inventory_sku_node_idx")]

    def __str__(self) -> str:
        return f"{self.fulfilment_node.code}: {self.sku.sku_code}"


class InventoryMovement(models.Model):
    class MovementType(models.TextChoices):
        RESERVE = "RESERVE", "Reservation hold"
        RELEASE = "RELEASE", "Reservation release"
        SALE = "SALE", "Sale"
        ADJUSTMENT = "ADJUSTMENT", "Adjustment"

    class Direction(models.TextChoices):
        IN = "IN", "Increase"
        OUT = "OUT", "Decrease"

    inventory = models.ForeignKey(Inventory, on_delete=models.PROTECT, related_name="movements")
    reservation_item = models.ForeignKey(
        "reservations.ReservationItem",
        on_delete=models.PROTECT,
        related_name="inventory_movements",
        null=True,
        blank=True,
    )
    movement_type = models.CharField(max_length=24, choices=MovementType.choices)
    quantity = models.BigIntegerField()
    direction = models.CharField(max_length=3, choices=Direction.choices, null=True, blank=True)
    reference_type = models.CharField(max_length=32, default="legacy")
    reference_id = models.CharField(max_length=64, default="legacy")
    operation_key = models.UUIDField(unique=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "inventory_movement"
        constraints = [
            models.CheckConstraint(
                condition=Q(movement_type__in=["RESERVE", "RELEASE", "SALE", "ADJUSTMENT"]),
                name="movement_type_valid",
            ),
            models.CheckConstraint(condition=Q(quantity__gt=0), name="movement_quantity_positive"),
            models.CheckConstraint(
                condition=(
                    Q(movement_type="ADJUSTMENT", direction__in=["IN", "OUT"])
                    | (~Q(movement_type="ADJUSTMENT") & Q(direction__isnull=True))
                ),
                name="movement_adjustment_direction",
            ),
        ]
        indexes = [models.Index(fields=["inventory", "created_at"], name="movement_inventory_time_idx")]

    def __str__(self) -> str:
        return f"{self.movement_type} {self.quantity} {self.inventory.sku.sku_code}"
