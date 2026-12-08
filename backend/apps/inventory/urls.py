from django.urls import path

from apps.inventory.views import InventoryDetailView, InventoryListView

app_name = "inventory"
urlpatterns = [
    path("", InventoryListView.as_view(), name="inventory-list"),
    path("<int:pk>/", InventoryDetailView.as_view(), name="inventory-detail"),
]
