"""Persisted, reviewable allocation decision metadata."""
from django.db import models


class AllocationPlan(models.Model):
    reservation = models.OneToOneField(
        "reservations.Reservation", on_delete=models.PROTECT, related_name="allocation_plan"
    )
    algorithm_used = models.CharField(max_length=40)
    optimality_proven = models.BooleanField(default=False)
    shipment_count_optimality_proven = models.BooleanField(default=False)
    explored_states = models.PositiveIntegerField(default=0)
    termination_reason = models.CharField(max_length=40)
    fallback_to_greedy = models.BooleanField(default=False)
    elapsed_ms = models.FloatField(default=0)
    distance_metric = models.CharField(max_length=32)
    total_distance_km = models.FloatField(null=True, blank=True)
    explanation = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "allocation_plan"
