import stripe
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.utils.decorators import method_decorator
from rest_framework import status
from rest_framework import viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import APIException
from rest_framework.permissions import IsAdminUser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.viewsets import ReadOnlyModelViewSet

from navi_backend.awards.models import RewardRedemption
from navi_backend.awards.services.redemption_service import release_redemptions
from navi_backend.awards.services.redemption_service import reverse_order_redemptions
from navi_backend.core.api import BaseModelViewSet
from navi_backend.core.api.mixins import UserScopedQuerySetMixin
from navi_backend.core.api.mixins.track_user_mixin import TrackUserMixin
from navi_backend.core.pagination import StandardResultsSetPagination
from navi_backend.core.permissions import IsOwner
from navi_backend.core.utils.decorators import require_body_params
from navi_backend.devices.models import NaviPort
from navi_backend.orders.models import Order
from navi_backend.orders.models import OrderCustomization
from navi_backend.orders.models import OrderItem
from navi_backend.orders.services.cancel_order_service import cancel_unclaimed_order
from navi_backend.orders.services.refund_order_service import AlreadyRefundedError
from navi_backend.orders.services.refund_order_service import NotChargedError
from navi_backend.orders.services.refund_order_service import RefundOrderService
from navi_backend.payments.services import StripePaymentService
from navi_backend.payments.tasks import cancel_stripe_setup_intent

from .permissions import CanUpdateOrder
from .serializers import OrderCustomizationSerializer
from .serializers import OrderItemSerializer
from .serializers import OrderSerializer
from .serializers import RefundRequestSerializer


class RefundConflict(APIException):
    status_code = status.HTTP_409_CONFLICT
    default_code = "refund_conflict"


class RefundFailed(APIException):
    status_code = status.HTTP_502_BAD_GATEWAY
    default_detail = "Refund could not be completed."
    default_code = "refund_failed"


# Order.price walks items + customizations and subtracts reward discounts, and
# OrderSerializer sums earned points: prefetch all of it so lists don't N+1.
ORDER_PREFETCH = (
    "items__customizations",
    "reward_redemptions__reward",
    "points_transactions",
)


class OrderViewSet(UserScopedQuerySetMixin, BaseModelViewSet):
    serializer_class = OrderSerializer
    pagination_class = StandardResultsSetPagination
    action_permissions = {
        "default": [IsOwner, IsAuthenticated],
        "create": [IsAuthenticated],
        "update": [IsAdminUser],
        "partial_update": [IsAuthenticated, CanUpdateOrder],
        "destroy": [IsAdminUser],
        "dispatch_order": [IsAdminUser],
    }

    def get_queryset(self):
        base = Order.objects.select_related("payment").prefetch_related(*ORDER_PREFETCH)
        if self.action == "list":
            # The client Orders screen is ALWAYS the caller's own orders, even
            # for staff. Admins view everyone's orders via /api/admin/orders/;
            # they don't leak onto the client portal.
            qs = base.filter(user=self.request.user)
            status_filter = self.request.query_params.get("status")
            if status_filter:
                qs = qs.filter(order_status=status_filter)
            return qs.order_by("-created_at")
        # retrieve + custom actions keep role-aware scoping (via the mixin) so
        # staff can still dispatch/act on any order by id.
        self.queryset = base
        return super().get_queryset()

    @action(detail=True, methods=["put"], name="Cancel Order")
    def cancel_order(self, request, pk=None):
        order = get_object_or_404(self.get_queryset(), id=pk)

        try:
            order.is_cancelable()
        except ValidationError as e:
            return Response({"detail": " ".join(e.messages)}, status=400)

        # The check above read an unlocked row; this is the one that decides.
        if not cancel_unclaimed_order(order.pk):
            return Response(
                {"detail": "Order must be in 'ordered' status to cancel."}, status=400
            )

        if order.payment and order.payment.stripe_setup_intent_id:
            cancel_stripe_setup_intent.apply_async(
                args=[order.payment.stripe_setup_intent_id],
            )

        return Response(
            {"detail": "Order cancelled successfully."},
            status=status.HTTP_200_OK,
        )

    @action(detail=True, methods=["post"], url_path="dispatch")
    @require_body_params("naviportId")
    def dispatch_order(self, request, pk=None):
        order = get_object_or_404(self.get_queryset(), id=pk)

        try:
            order.is_dispatchable()
        except ValidationError as e:
            return Response({"detail": " ".join(e.messages)}, status=400)

        navi_port = get_object_or_404(NaviPort, id=request.data["naviportId"])

        # Charge the saved card for this port's tax before marking the order
        # sent, mirroring the machine scan flow. Don't dispatch on a decline.
        order.navi_port = navi_port
        order.save(update_fields=["navi_port"])
        try:
            StripePaymentService.charge_order(order)
        except (stripe.error.StripeError, ValueError) as e:
            return Response(
                {"detail": "Payment could not be completed.", "error": str(e)},
                status=402,
            )

        order.order_status = "S"
        order.save(update_fields=["order_status"])

        serializer = self.get_serializer(order)
        return Response(serializer.data, status=status.HTTP_200_OK)

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        self.perform_create(serializer)
        order = serializer.instance

        client_secret = order._stripe_client_secret  # noqa: SLF001
        output_data = OrderSerializer(order, context=self.get_serializer_context()).data
        headers = self.get_success_headers(output_data)
        return Response(
            {
                "order": output_data,
                "client_secret": client_secret,
            },
            status=status.HTTP_201_CREATED,
            headers=headers,
        )

    def perform_create(self, serializer):
        serializer.validated_data["user"] = self.request.user
        super().perform_create(serializer)

    @transaction.atomic
    def perform_update(self, serializer):
        super().perform_update(serializer)
        # Staff can cancel by editing the status directly.
        if serializer.instance.order_status == "C":
            reverse_order_redemptions([serializer.instance.pk])

    @transaction.atomic
    def perform_destroy(self, instance):
        release_redemptions(instance.reward_redemptions.all())
        super().perform_destroy(instance)


# The refund action calls Stripe; a request-wide transaction would roll back
# local state after the money already moved. RefundOrderService commits itself.
@method_decorator(transaction.non_atomic_requests, name="dispatch")
class AdminOrderViewSet(ReadOnlyModelViewSet):
    """Every user's orders, for the admin panel table.

    Explicitly admin-only and unscoped — this is the counterpart to the client
    OrderViewSet, whose list is always scoped to the caller. Read-only apart
    from the staff refund action; dispatch/cancel stay on OrderViewSet.
    """

    serializer_class = OrderSerializer
    permission_classes = [IsAdminUser]
    pagination_class = StandardResultsSetPagination

    def get_queryset(self):
        qs = Order.objects.select_related("payment").prefetch_related(*ORDER_PREFETCH)
        status_filter = self.request.query_params.get("status")
        if status_filter:
            qs = qs.filter(order_status=status_filter)
        return qs.order_by("-created_at")

    @action(detail=True, methods=["post"], url_path="refund")
    def refund(self, request, pk=None):
        """Fully refund a charged order and cancel it."""
        order = self.get_object()
        serializer = RefundRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            result = RefundOrderService.refund(
                order.pk, serializer.validated_data["reason"]
            )
        except NotChargedError as exc:
            msg = "Order has not been charged."
            raise RefundConflict(msg) from exc
        except AlreadyRefundedError as exc:
            msg = "Order has already been refunded."
            raise RefundConflict(msg) from exc
        except stripe.error.StripeError as exc:
            raise RefundFailed from exc

        return Response(
            {
                "order_id": result.order_id,
                "order_status": result.order_status,
                "payment_status": result.payment_status,
                "refund_id": result.refund_id,
                "amount": f"{result.amount:.2f}",
            }
        )


class OrderItemViewSet(UserScopedQuerySetMixin, BaseModelViewSet):
    serializer_class = OrderItemSerializer
    user_field = "order__user"
    action_permissions = {
        "default": [IsOwner, IsAuthenticated],
        "create": [IsAuthenticated],
        "destroy": [IsAdminUser],
        "dispatch_order": [IsAdminUser],
    }

    def get_queryset(self):
        self.queryset = OrderItem.objects.filter(order_id=self.kwargs.get("order_pk"))
        return super().get_queryset()

    @transaction.atomic
    def perform_destroy(self, instance):
        release_redemptions(
            RewardRedemption.objects.filter(
                Q(order_item=instance) | Q(order_customization__order_item=instance)
            )
        )
        super().perform_destroy(instance)

    def get_parent_order(self):
        order_pk = self.kwargs.get("order_pk")
        order_viewset = OrderViewSet()
        order_viewset.request = self.request
        return order_viewset.get_queryset().filter(pk=order_pk).first()

    def perform_create(self, serializer):
        order = self.get_parent_order()

        if (not order) or (
            not self.request.user.is_staff and order.user != self.request.user
        ):
            msg = "Incorrect user for order item."
            raise Http404(msg)
        if serializer.validated_data["order"].pk != order.pk:
            msg = "Order in data does not match the order in the url."
            raise Http404(msg)
        serializer.save(
            order=order,
            unit_price=serializer.validated_data["menu_item"].price,
            created_by=self.request.user,
            updated_by=self.request.user,
        )


class OrderCustomizationViewSet(TrackUserMixin, viewsets.ModelViewSet):
    serializer_class = OrderCustomizationSerializer

    @transaction.atomic
    def perform_destroy(self, instance):
        release_redemptions(instance.reward_redemptions.all())
        super().perform_destroy(instance)

    def get_parent_order(self):
        order_pk = self.kwargs.get("order_pk")
        order_viewset = OrderViewSet()
        order_viewset.request = self.request
        return order_viewset.get_queryset().filter(pk=order_pk).first()

    def get_parent_order_item(self):
        order_item_pk = self.kwargs.get("order_item_pk")
        order_item_viewset = OrderItemViewSet()
        order_item_viewset.request = self.request
        order_item_viewset.kwargs = self.kwargs
        return order_item_viewset.get_queryset().filter(pk=order_item_pk).first()

    def get_queryset(self):
        order = self.get_parent_order()
        order_item = self.get_parent_order_item()
        if not order_item or not order:
            return OrderCustomization.objects.none()

        return OrderCustomization.objects.filter(order_item_id=order_item.pk)

    def perform_create(self, serializer):
        order = self.get_parent_order()
        order_item = self.get_parent_order_item()

        if (not order) or (
            not self.request.user.is_staff and order.user != self.request.user
        ):
            msg = "Incorrect user for order item."
            raise Http404(msg)
        if not order_item:
            msg = "Incorrect order item for customization."
            raise Http404(msg)
        serializer.save(
            order_item=order_item,
            unit_price=serializer.validated_data["customization"].price,
            created_by=self.request.user,
            updated_by=self.request.user,
        )
