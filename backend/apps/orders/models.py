"""Confirmed customer orders created atomically with inventory sale confirmation."""
import uuid

from django.db import models
from django.db.models import Q


class CustomerOrder(models.Model):
    class Status(models.TextChoices):
        CONFIRMED = "CONFIRMED", "Confirmed"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    saga = models.OneToOneField("checkout.CheckoutSaga", on_delete=models.PROTECT, related_name="order")
    reservation = models.OneToOneField(
        "reservations.Reservation", on_delete=models.PROTECT, related_name="order"
    )
    customer_id = models.CharField(max_length=128)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.CONFIRMED)
    total_amount = models.DecimalField(max_digits=14, decimal_places=2)
    currency = models.CharField(max_length=3)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "customer_order"
        constraints = [
            models.CheckConstraint(condition=Q(total_amount__gte=0), name="order_total_nonnegative"),
            models.CheckConstraint(condition=Q(status="CONFIRMED"), name="order_status_valid"),
        ]


class OrderItem(models.Model):
    order = models.ForeignKey(CustomerOrder, on_delete=models.PROTECT, related_name="items")
    sku = models.ForeignKey("inventory.SKU", on_delete=models.PROTECT, related_name="order_items")
    fulfilment_node = models.ForeignKey(
        "inventory.FulfilmentNode", on_delete=models.PROTECT, related_name="order_items"
    )
    quantity = models.PositiveBigIntegerField()
    unit_price = models.DecimalField(max_digits=12, decimal_places=2)
    currency = models.CharField(max_length=3)

    class Meta:
        db_table = "order_item"
        constraints = [
            models.UniqueConstraint(
                fields=["order", "sku", "fulfilment_node"], name="order_sku_node_unique"
            ),
            models.CheckConstraint(condition=Q(quantity__gt=0), name="order_item_quantity_positive"),
            models.CheckConstraint(condition=Q(unit_price__gte=0), name="order_item_price_nonnegative"),
        ]
