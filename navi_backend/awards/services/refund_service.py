"""Put a customer's points right after their order is refunded."""

from django.db import transaction

from navi_backend.awards.services.points_service import reverse_order_points
from navi_backend.awards.services.redemption_service import reverse_order_redemptions


@transaction.atomic
def settle_refunded_order(order):
    """Hand back redeemed points, then take back the points the order earned.

    In that order, so returned points can cover the ones being taken back.
    Idempotent: safe for retries and for the Stripe webhook that follows a
    refund made in the app.
    """
    reverse_order_redemptions([order.pk])
    reverse_order_points(order)
