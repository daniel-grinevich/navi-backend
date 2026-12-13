from decimal import Decimal

from django.db import migrations
from django.db.models import Count
from django.db.models import F
from django.db.models.functions import Greatest


def _order_total(apps, order_id):
    """``Order.price`` as it was before rewards (historical models lack it)."""
    OrderItem = apps.get_model("orders", "OrderItem")
    OrderCustomization = apps.get_model("orders", "OrderCustomization")
    items = OrderItem.objects.filter(order_id=order_id)
    extras = OrderCustomization.objects.filter(order_item__order_id=order_id)
    lines = [*items, *extras]
    return sum((line.unit_price * line.quantity for line in lines), Decimal("0.00"))


def dedupe_order_points(apps, schema_editor):
    """Keep one ORDER ledger entry per order before it becomes unique (0006).

    The old ``.exists()`` idempotency check could race on retried tasks. Any
    duplicate grant is removed and its points, order count and spend are taken
    back off the account, so balances match the ledger again.
    """
    PointsTransaction = apps.get_model("awards", "PointsTransaction")
    UserLoyalty = apps.get_model("awards", "UserLoyalty")

    duplicated_order_ids = (
        PointsTransaction.objects.filter(reason="order", order__isnull=False)
        .order_by()
        .values("order")
        .annotate(entries=Count("id"))
        .filter(entries__gt=1)
        .values_list("order", flat=True)
    )
    for order_id in list(duplicated_order_ids):
        entries = list(
            PointsTransaction.objects.filter(reason="order", order_id=order_id).order_by(
                "created_at"
            )
        )
        order_total = _order_total(apps, order_id)
        for extra in entries[1:]:
            UserLoyalty.objects.filter(user_id=extra.user_id).update(
                balance_points=Greatest(F("balance_points") - extra.points, 0),
                lifetime_points=Greatest(F("lifetime_points") - extra.points, 0),
                orders_completed=Greatest(F("orders_completed") - 1, 0),
                total_spent=Greatest(F("total_spent") - order_total, Decimal("0.00")),
            )
            extra.delete()


class Migration(migrations.Migration):
    dependencies = [
        ("awards", "0004_award_category_useraward_level_history"),
        ("orders", "0011_alter_machineerrorlog_created_by_and_more"),
    ]

    operations = [
        migrations.RunPython(dedupe_order_points, migrations.RunPython.noop),
    ]
