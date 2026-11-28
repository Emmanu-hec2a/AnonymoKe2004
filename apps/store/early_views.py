from apps.profiles.storage import MediaStorageUnavailable
from rest_framework import serializers
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from .early_reveal import offer, order_data, photo, privacy_state, reserve, set_privacy
from .models import EarlyRevealOrder


class PrivateView(APIView):
    permission_classes = [IsAuthenticated]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "early_reveal_read"

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        response["Cache-Control"] = "no-store, private"
        return response


class PrivacyWrite(serializers.Serializer):
    enabled = serializers.BooleanField()
    version = serializers.CharField(max_length=64)


class EarlyPrivacyView(PrivateView):
    def get(self, request):
        return Response(privacy_state(request.user))

    def put(self, request):
        data = PrivacyWrite(data=request.data)
        data.is_valid(raise_exception=True)
        try:
            result = set_privacy(
                request.user,
                value=data.validated_data["enabled"],
                version=data.validated_data["version"],
            )
        except ValueError as error:
            return Response({"error": {"code": str(error)}}, status=400)
        return Response(result)


class EarlyOfferView(PrivateView):
    def get(self, request, match_id):
        try:
            return Response(offer(request.user, match_id))
        except ValueError as error:
            return Response({"error": {"code": str(error)}}, status=404)


class CheckoutWrite(serializers.Serializer):
    phone = serializers.CharField(max_length=20)


class EarlyCheckoutView(PrivateView):
    throttle_scope = "early_reveal_checkout"

    def post(self, request, match_id):
        data = CheckoutWrite(data=request.data)
        data.is_valid(raise_exception=True)
        try:
            order = reserve(
                request.user,
                match_id,
                data.validated_data["phone"],
                request.headers.get("Idempotency-Key", ""),
            )
        except ValueError as error:
            return Response({"error": {"code": str(error)}}, status=409)
        return Response(order_data(order), status=202)


class EarlyOrderView(PrivateView):
    def get(self, request, order_id):
        order = (
            EarlyRevealOrder.objects.filter(
                pk=order_id, viewer=request.user, purchase__user=request.user
            )
            .select_related("purchase")
            .first()
        )
        if not order:
            return Response({"error": {"code": "purchase_not_found"}}, status=404)
        return Response(order_data(order))


class EarlyPhotoView(PrivateView):
    def get(self, request, match_id):
        try:
            return Response(photo(request.user, match_id))
        except ValueError as error:
            return Response({"error": {"code": str(error)}}, status=403)
        except MediaStorageUnavailable:
            return Response({"error": {"code": "media_storage_unavailable"}}, status=503)
