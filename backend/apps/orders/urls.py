from django.urls import path

from apps.orders.allocation_views import OrderAllocationExplanationView

urlpatterns = [
    path("<uuid:order_id>/allocation-explanation/", OrderAllocationExplanationView.as_view(), name="order-allocation-explanation"),
]
