"""Project URL configuration."""
from django.contrib import admin
from django.http import JsonResponse
from django.urls import include, path
from django.db import DatabaseError, connection
from drf_spectacular.views import SpectacularAPIView, SpectacularSwaggerView
from config.celery import app as celery_app

def health(_request):
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
            cursor.fetchone()
    except DatabaseError:
        return JsonResponse({"status": "unavailable", "database": "unavailable"}, status=503)
    try:
        with celery_app.connection_for_read() as broker_connection:
            broker_connection.ensure_connection(max_retries=0)
    except Exception:
        return JsonResponse(
            {"status": "unavailable", "database": "ok", "broker": "unavailable"}, status=503
        )
    return JsonResponse({"status": "ok", "database": "ok", "broker": "ok"})

urlpatterns = [
    path("health/", health, name="health"),
    path("admin/", admin.site.urls),
    path("api/inventory/", include("apps.inventory.urls")),
    path("api/reservations/", include("apps.reservations.urls")),
    path("api/checkout/", include("apps.checkout.urls")),
    path("api/orders/", include("apps.orders.urls")),
    path("api/schema/", SpectacularAPIView.as_view(), name="schema"),
    path("api/docs/", SpectacularSwaggerView.as_view(url_name="schema"), name="swagger-ui"),
]
