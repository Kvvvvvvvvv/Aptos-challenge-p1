from django.urls import path

from apps.reservations.views import ReservationCreateView, ReservationDetailView

app_name = "reservations"
urlpatterns = [
    path("", ReservationCreateView.as_view(), name="reservation-create"),
    path("<uuid:pk>/", ReservationDetailView.as_view(), name="reservation-detail"),
]
