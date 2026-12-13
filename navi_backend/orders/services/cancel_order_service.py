"""Cancel an order that no machine has claimed yet, returning reward points.

The cancel and a machine's claim are both single conditional UPDATEs on an
"ordered" row, so exactly one of them wins: a claimed drink is never cancelled
underneath the machine, and its points are never handed back.
"""

from django.db import transaction
from django.utils import timezone

from navi_backend.awards.services.redemption_service import reverse_order_redemptions
from navi_backend.orders.models import Order
from navi_backend.orders.models import Status


@transaction.atomic
def cancel_unclaimed_order(order_id, *, reason=""):
    """Returns False (and changes nothing) if the order is no longer open."""
    updated = Order.objects.filter(pk=order_id, order_status=Status.ORDERED).update(
        order_status=Status.CANCELLED,
        cancel_reason=reason,
        updated_at=timezone.now(),
    )
    if not updated:
        return False
    reverse_order_redemptions([order_id])
    return True
