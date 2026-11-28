from django.urls import path

from .early_views import (
    EarlyCheckoutView,
    EarlyOfferView,
    EarlyOrderView,
    EarlyPhotoView,
    EarlyPrivacyView,
)
from .views import (
    DarajaCallbackView,
    EntitlementListView,
    ProductListView,
    PurchaseCreateView,
    PurchaseDetailView,
)

urlpatterns = [
    path("me/early-reveal/privacy/", EarlyPrivacyView.as_view()),
    path("matches/<uuid:match_id>/early-reveal/", EarlyOfferView.as_view()),
    path("matches/<uuid:match_id>/early-reveal/checkout/", EarlyCheckoutView.as_view()),
    path("matches/<uuid:match_id>/early-reveal/photo/", EarlyPhotoView.as_view()),
    path("early-reveal/orders/<uuid:order_id>/", EarlyOrderView.as_view()),
    path("store/products/", ProductListView.as_view(), name="store-products"),
    path("purchases/", PurchaseCreateView.as_view(), name="purchase-create"),
    path("purchases/<uuid:purchase_id>/", PurchaseDetailView.as_view(), name="purchase-detail"),
    path("me/entitlements/", EntitlementListView.as_view(), name="entitlements"),
    path(
        "payments/daraja/callback/<str:callback_token>/",
        DarajaCallbackView.as_view(),
        name="daraja-callback",
    ),
]
