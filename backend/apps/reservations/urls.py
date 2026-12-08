from django.urls import path

from apps.reservations.views import (
    ReservationCancelView,
    ReservationCollectionView,
    ReservationDetailView,
)

app_name = "reservations"
urlpatterns = [
    path("", ReservationCollectionView.as_view(), name="reservation-collection"),
    path("<uuid:pk>/", ReservationDetailView.as_view(), name="reservation-detail"),
    path("<uuid:pk>/cancel/", ReservationCancelView.as_view(), name="reservation-cancel"),
]
