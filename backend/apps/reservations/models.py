"""Persisted cart reservations and their fulfilment-node stock allocations."""
import uuid

from django.db import models
from django.db.models import F, Q


class Reservation(models.Model):
    class Status(models.TextChoices):
        PENDING = "PENDING", "Pending stock assignment"
        ACTIVE = "ACTIVE", "Active cart hold"
        CHECKOUT_PENDING = "CHECKOUT_PENDING", "Owned by checkout saga"
        CONFIRMED = "CONFIRMED", "Confirmed sale"
        CANCELLED = "CANCELLED", "Cancelled"
        EXPIRED = "EXPIRED", "Expired"
        COMPENSATED = "COMPENSATED", "Compensated"
        REJECTED = "REJECTED", "Rejected"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    customer_id = models.CharField(max_length=128, null=True, blank=True)
    customer_latitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    customer_longitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    status = models.CharField(max_length=24, choices=Status.choices, default=Status.PENDING)
    created_at = models.DateTimeField(auto_now_add=True)
    held_at = models.DateTimeField(null=True, blank=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    confirmed_at = models.DateTimeField(null=True, blank=True)
    cancelled_at = models.DateTimeField(null=True, blank=True)
    expired_at = models.DateTimeField(null=True, blank=True)
    compensated_at = models.DateTimeField(null=True, blank=True)
    failure_code = models.CharField(max_length=64, null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)
    idempotency_record = models.OneToOneField(
        "idempotency.IdempotencyRecord",
        on_delete=models.PROTECT,
        related_name="reservation",
    )

    class Meta:
        db_table = "reservation"
        constraints = [
            models.CheckConstraint(
                condition=(Q(customer_latitude__isnull=True, customer_longitude__isnull=True)
                           | Q(customer_latitude__isnull=False, customer_longitude__isnull=False)),
                name="reservation_customer_coordinates_pair",
            ),
            models.CheckConstraint(
                condition=Q(customer_latitude__isnull=True) | Q(customer_latitude__gte=-90, customer_latitude__lte=90),
                name="reservation_customer_latitude_range",
            ),
            models.CheckConstraint(
                condition=Q(customer_longitude__isnull=True) | Q(customer_longitude__gte=-180, customer_longitude__lte=180),
                name="reservation_customer_longitude_range",
            ),
            models.CheckConstraint(
                condition=Q(
                    status__in=[
                        "PENDING", "ACTIVE", "CHECKOUT_PENDING", "CONFIRMED", "CANCELLED",
                        "EXPIRED", "COMPENSATED", "REJECTED",
                    ]
                ),
                name="reservation_status_valid",
            ),
            models.CheckConstraint(
                condition=(
                    Q(status="PENDING", held_at__isnull=True, expires_at__isnull=True)
                    | Q(status="REJECTED", held_at__isnull=True, expires_at__isnull=True)
                    | (
                        Q(status__in=["ACTIVE", "CHECKOUT_PENDING", "CONFIRMED", "CANCELLED", "EXPIRED", "COMPENSATED"])
                        & Q(held_at__isnull=False, expires_at__isnull=False)
                    )
                ),
                name="reservation_hold_timestamps_consistent",
            ),
            models.CheckConstraint(
                condition=Q(expires_at__isnull=True) | Q(expires_at__gt=F("held_at")),
                name="reservation_expiry_after_hold",
            ),
        ]
        indexes = [
            models.Index(fields=["status", "expires_at"], name="reservation_expiry_idx"),
            models.Index(fields=["customer_id", "created_at"], name="reservation_customer_idx"),
        ]

    def __str__(self) -> str:
        return f"Reservation {self.pk} ({self.status})"


class ReservationItem(models.Model):
    reservation = models.ForeignKey(Reservation, on_delete=models.PROTECT, related_name="items")
    sku = models.ForeignKey("inventory.SKU", on_delete=models.PROTECT, related_name="reservation_items")
    requested_quantity = models.BigIntegerField()
    unit_price_minor = models.BigIntegerField()
    currency = models.CharField(max_length=3)

    class Meta:
        db_table = "reservation_item"
        constraints = [
            models.UniqueConstraint(fields=["reservation", "sku"], name="reservation_item_sku_unique"),
            models.CheckConstraint(
                condition=Q(requested_quantity__gt=0), name="reservation_item_qty_positive"
            ),
            models.CheckConstraint(
                condition=Q(unit_price_minor__gte=0), name="reservation_item_price_nonnegative"
            ),
        ]

    def __str__(self) -> str:
        return f"{self.sku.sku_code} x {self.requested_quantity}"


class ReservationItemAllocation(models.Model):
    reservation_item = models.ForeignKey(
        ReservationItem, on_delete=models.PROTECT, related_name="allocations"
    )
    inventory = models.ForeignKey(
        "inventory.Inventory", on_delete=models.PROTECT, related_name="reservation_allocations"
    )
    allocated_quantity = models.BigIntegerField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "reservation_item_allocation"
        constraints = [
            models.UniqueConstraint(
                fields=["reservation_item", "inventory"], name="reservation_item_inventory_unique"
            ),
            models.CheckConstraint(
                condition=Q(allocated_quantity__gt=0), name="reservation_allocation_qty_positive"
            ),
        ]
        indexes = [
            models.Index(fields=["inventory", "reservation_item"], name="res_alloc_inventory_idx")
        ]

    def __str__(self) -> str:
        return f"{self.inventory_id}: {self.allocated_quantity}"
