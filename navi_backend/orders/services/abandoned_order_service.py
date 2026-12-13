"""Release reward points held by orders whose checkout was never finished.

Points are spent when the order is placed, before the customer saves a card.
If they walk away from the payment sheet nothing else would ever hand the
points back, so celery-beat cancels those orders after a grace period.
"""

from datetime import timedelta
from functools import partial

import stripe
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from navi_backend.awards.choices import RedemptionStatus
from navi_backend.core.logging import get_logger
from navi_backend.orders.models import Order
from navi_backend.orders.models import Status
from navi_backend.orders.services.cancel_order_service import cancel_unclaimed_order
from navi_backend.orders.utils import broadcast_order_status
from navi_backend.orders.utils import notify_port_queue_changed
from navi_backend.payments.services import StripePaymentService

logger = get_logger(__name__)

ABANDONED_REASON = "Payment was never completed"


def cancel_abandoned_reward_orders(now=None):
    """Cancel stale, cardless orders holding points. Returns how many."""
    cutoff = (now or timezone.now()) - timedelta(
        minutes=settings.ABANDONED_REWARD_ORDER_MINUTES
    )
    orders = (
        Order.objects.filter(
            order_status=Status.ORDERED,
            created_at__lt=cutoff,
            # "canceled": a previous run got as far as Stripe, then died.
            payment__status__in=("requires_setup", "canceled"),
            reward_redemptions__status=RedemptionStatus.APPLIED,
        )
        .select_related("payment", "navi_port")
        .distinct()
    )
    return sum(_cancel_abandoned(order) for order in orders)


def _cancel_abandoned(order):
    try:
        if not _close_checkout(order.payment):
            return False
    except stripe.error.StripeError:
        # One bad order mustn't block the rest; the next run tries it again.
        logger.exception("abandoned_order_cancel_failed", order_id=order.id)
        return False

    with transaction.atomic():
        if not cancel_unclaimed_order(order.pk, reason=ABANDONED_REASON):
            return False
        transaction.on_commit(
            partial(broadcast_order_status, order.id, Status.CANCELLED), robust=True
        )
        transaction.on_commit(
            partial(notify_port_queue_changed, order.navi_port), robust=True
        )
    logger.info("abandoned_reward_order_cancelled", order_id=order.id)
    return True


def _close_checkout(payment):
    """Cancel the SetupIntent so a card can no longer be saved to it.

    Returns False if the customer did save one: Stripe refuses to cancel a
    succeeded SetupIntent, which also covers a late or missed webhook.
    """
    if payment.status == "canceled":
        return True
    setup_intent_id = payment.stripe_setup_intent_id
    try:
        StripePaymentService.cancel_setup_intent(setup_intent_id)
    except stripe.error.InvalidRequestError:
        return stripe.SetupIntent.retrieve(setup_intent_id).status == "canceled"
    return True
