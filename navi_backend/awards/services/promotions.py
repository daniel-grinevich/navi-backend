"""Bonus points from scheduled promotions for a completed order.

:func:`lock_in_promotions` saves which promotions are live at checkout.
:func:`promotion_bonuses` says what each of them is worth for the completed
order and never writes. ``points_service.process_order`` records
the results as ``PROMOTION_BONUS`` ledger entries.
"""

from decimal import Decimal

from navi_backend.awards.choices import PointsReason
from navi_backend.awards.choices import PromotionEffect
from navi_backend.awards.choices import PromotionScope
from navi_backend.awards.models import LoyaltySettings
from navi_backend.awards.models import OrderPromotion
from navi_backend.awards.models import PointsTransaction
from navi_backend.awards.models import Promotion
from navi_backend.awards.models import RewardRedemption

ZERO = Decimal("0.00")


def lock_in_promotions(order):
    """Remember which promotions are live for a freshly placed ``order``."""
    OrderPromotion.objects.bulk_create(
        [
            OrderPromotion(order=order, promotion=promotion)
            for promotion in Promotion.objects.live(order.created_at)
        ]
    )


def promotion_bonuses(order, settings=None):
    """Return ``[(promotion, points), ...]`` for every promotion that pays out.

    Only promotions locked in at checkout count: a "2-5pm" deal applies when the
    customer ordered, not when the machine finished the drink.

    * A line's points come from what the customer actually paid for it (after
      reward discounts) x ``points_per_dollar``.
    * Multipliers never stack: each line gets the single highest multiplier
      among its item/category/customization promotions and any eligible
      order-wide one. The extra ``(multiplier - 1) x line points`` is credited
      to that promotion.
      Fractions are kept per line and rounded down once per promotion.
    * Fixed item/category/customization bonuses stack, per unit paid for.
    * Fixed order-wide bonuses are added once.
    """
    if order.user_id is None:
        return []

    promotions = list(Promotion.objects.filter(orders_placed__order=order))
    if not promotions:
        return []

    rate = (settings or LoyaltySettings.load()).points_per_dollar
    order_wide = [
        promotion
        for promotion in promotions
        if promotion.scope == PromotionScope.ORDER
        and _order_promotion_applies(promotion, order)
    ]
    per_line = [p for p in promotions if p.scope != PromotionScope.ORDER]
    discounts = _discounts_by_line(order)

    totals: dict[object, tuple[Promotion, Decimal]] = {}
    items = order.items.select_related("menu_item").prefetch_related("customizations")
    for item in items:
        _add_line_bonuses(item, per_line, order_wide, rate, discounts, totals)

    for promotion in order_wide:
        if promotion.effect == PromotionEffect.FIXED:
            _credit(totals, promotion, promotion.bonus_points)

    return [
        (promotion, int(points))
        for promotion, points in totals.values()
        if int(points) > 0
    ]


def _add_line_bonuses(item, per_line, order_wide, rate, discounts, totals):  # noqa: PLR0913
    item_discounts, customization_discounts = discounts
    customizations = list(item.customizations.all())
    line_discount = item_discounts.get(item.pk, ZERO) + sum(
        (customization_discounts.get(oc.pk, ZERO) for oc in customizations),
        ZERO,
    )
    paid = item.price - line_discount
    if paid <= 0:
        return

    matching = [
        promotion for promotion in per_line if promotion.matches_order_item(item)
    ]

    multipliers = [
        promotion
        for promotion in (*matching, *order_wide)
        if promotion.effect == PromotionEffect.MULTIPLIER
    ]
    if multipliers:
        best = max(multipliers, key=lambda promotion: promotion.multiplier)
        _credit(totals, best, paid * rate * (best.multiplier - 1))

    for promotion in matching:
        if promotion.effect != PromotionEffect.FIXED:
            continue
        units = _paid_units(promotion, item, customizations, discounts)
        _credit(totals, promotion, promotion.bonus_points * units)


def _paid_units(promotion, item, customizations, discounts):
    """Units of the promoted thing the customer paid for (redeemed units excluded)."""
    item_discounts, customization_discounts = discounts
    if promotion.scope == PromotionScope.CUSTOMIZATION:
        return sum(
            max(0, oc.quantity - (1 if oc.pk in customization_discounts else 0))
            for oc in customizations
            if oc.customization_id == promotion.customization_id
        )
    return max(0, item.quantity - (1 if item.pk in item_discounts else 0))


def _discounts_by_line(order):
    item_discounts = {}
    customization_discounts = {}
    redemptions = RewardRedemption.objects.filter(order=order).only(
        "order_item_id",
        "order_customization_id",
        "discount_amount",
    )
    for redemption in redemptions:
        if redemption.order_item_id:
            item_discounts[redemption.order_item_id] = redemption.discount_amount
        else:
            customization_discounts[redemption.order_customization_id] = (
                redemption.discount_amount
            )
    return item_discounts, customization_discounts


def _order_promotion_applies(promotion, order):
    if (
        promotion.min_order_total is not None
        and order.price < promotion.min_order_total
    ):
        return False
    return not promotion.first_order_only or _is_first_order(order)


def _is_first_order(order):
    """Whether ``order`` is the one that gets the customer's first-order bonus.

    It is unless an earlier order was completed, or another order already took
    the bonus. Checking both keeps it to exactly one order, whichever of two
    close orders is processed first.
    """
    # type(order) avoids importing orders.models into the awards services.
    earlier_completed = (
        type(order)
        .objects.filter(
            user_id=order.user_id,
            order_status="D",
            is_test=False,
            created_at__lt=order.created_at,
        )
        .exclude(pk=order.pk)
    )
    if earlier_completed.exists():
        return False
    return (
        not PointsTransaction.objects.filter(
            user_id=order.user_id,
            reason=PointsReason.PROMOTION_BONUS,
            promotion__first_order_only=True,
        )
        .exclude(order=order)
        .exclude(order__order_status="C")
        .exists()
    )


def _credit(totals, promotion, points):
    if points <= 0:
        return
    _, current = totals.get(promotion.pk, (promotion, ZERO))
    totals[promotion.pk] = (promotion, current + points)
