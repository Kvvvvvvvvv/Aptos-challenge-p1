from django.urls import path

from apps.checkout.views import CheckoutDetailView, CheckoutStartView

app_name = "checkout"
urlpatterns = [
    path("", CheckoutStartView.as_view(), name="checkout-start"),
    path("<uuid:checkout_id>/", CheckoutDetailView.as_view(), name="checkout-detail"),
]
