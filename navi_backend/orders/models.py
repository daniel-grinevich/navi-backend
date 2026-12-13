import secrets
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator
from django.core.validators import MinValueValidator
from django.db import models
from django.utils.translation import gettext_lazy as _

from navi_backend.awards.choices import RedemptionStatus
from navi_backend.core.models import AuditModel
from navi_backend.core.models import SlugifiedModel
from navi_backend.core.models import UUIDModel
from navi_backend.devices.models import NaviPort
from navi_backend.menu.models import Customization
from navi_backend.menu.models import MenuItem
from navi_backend.payments.models import Payment
from navi_backend.users.models import User


class Status(models.TextChoices):
    ORDERED = "O", _("Ordered")
    SENT = "S", _("Sent")
    DONE = "D", _("Done")
    CANCELLED = "C", _("Cancelled")


def generate_qr_nonce():
    """Random per-order value folded into the signed pickup QR (see orders/qr.py)."""
    return secrets.token_urlsafe(16)


class Order(
    UUIDModel,
    SlugifiedModel,
    AuditModel,
):
    user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)
    navi_port = models.ForeignKey(
        NaviPort, on_delete=models.SET_NULL, null=True, blank=True
    )
    payment = models.OneToOneField(
        Payment,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
    )
    cart_token = models.CharField(max_length=255, blank=False, null=False)
    order_status = models.CharField(
        _("Order Status"),
        max_length=1,
        choices=Status.choices,
        default=Status.ORDERED,
        db_index=True,
        help_text=_("Order status"),
    )
    # Lock/lease: which Pi currently holds this order and when it claimed it.
    # Set atomically when an order moves O -> S so no other Pi can take it; a
    # stale claim (crashed Pi) can be reclaimed once claimed_at ages out.
    claimed_by = models.ForeignKey(
        "devices.RaspberryPi",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="claimed_orders",
        help_text=_("Raspberry Pi that currently holds this order."),
    )
    claimed_at = models.DateTimeField(null=True, blank=True)
    # Staff-created $0 order for exercising a device end to end. Never charged,
    # invoiced, or counted toward awards.
    is_test = models.BooleanField(default=False, db_index=True)
    # Rotated on every claim/release/complete so previously shown QR codes
    # (screenshots) stop scanning once the order moves.
    qr_nonce = models.CharField(
        max_length=32, default=generate_qr_nonce, editable=False
    )
    # Why a cancelled order was cancelled (machine failure, staff refund, ...).
    cancel_reason = models.TextField(blank=True, default="")

    def __str__(self):
        return f"{self.user} (v{self.created_at})"

    @property
    def subtotal(self):
        """Sum of line prices before any reward discounts."""
        total = Decimal("0.00")
        if self.pk:
            for item in self.items.all():
                total += item.price
        return total

    @property
    def discount_total(self):
        """Reward discounts on this order (prefetch ``reward_redemptions``).

        Every redemption counts, reversed ones included: reversing a redemption
        refunds the points but never changes what the order cost.
        """
        if not self.pk:
            return Decimal("0.00")
        return sum(
            (
                redemption.discount_amount
                for redemption in self.reward_redemptions.all()
            ),
            Decimal("0.00"),
        )

    @property
    def price(self):
        """What the customer pays. Hard floor at $0.00."""
        return max(Decimal("0.00"), self.subtotal - self.discount_total)

    @property
    def is_covered_by_rewards(self):
        """True when reward discounts bring the price to $0: nothing to charge.

        Only redemptions that still hold the customer's points count, so an
        order whose points were handed back is never given away. A $0 price on
        its own (e.g. an order without items) is not enough either.
        """
        if self.price > 0:
            return False
        redemptions = list(self.reward_redemptions.all())
        return bool(redemptions) and all(
            redemption.status == RedemptionStatus.APPLIED for redemption in redemptions
        )

    def is_dispatchable(self):
        if self.order_status != "O":
            msg = "Order must be in 'ordered' status to dispatch."
            raise ValidationError(msg)
        if self.is_covered_by_rewards:
            return
        if not self.payment:
            msg = "Order has no payment associated."
            raise ValidationError(msg)
        if self.payment.status != "ready":
            msg = "Payment method is not ready to charge."
            raise ValidationError(msg)

    def is_cancelable(self):
        if self.order_status != "O":
            msg = "Order must be in 'ordered' status to cancel."
            raise ValidationError(msg)

    def clean(self):
        # price itself can't go negative (it is floored); reject the state that
        # would need the floor instead of silently hiding it.
        if self.discount_total > self.subtotal:
            raise ValidationError(
                {"price": _("Reward discounts cannot exceed the order subtotal.")}
            )

    def save(self, *args, **kwargs):
        return super().save(*args, **kwargs)


class OrderItem(
    UUIDModel,
    SlugifiedModel,
    AuditModel,
):
    menu_item = models.ForeignKey(MenuItem, on_delete=models.SET_NULL, null=True)
    order = models.ForeignKey(
        Order, on_delete=models.SET_NULL, null=True, related_name="items"
    )
    quantity = models.IntegerField(
        default=1,
        validators=[
            MaxValueValidator(100),
            MinValueValidator(1),
        ],
    )
    unit_price = models.DecimalField(
        _("Unit Price"),
        decimal_places=2,
        max_digits=8,
        # $0 is allowed for staff test orders; customer items are always
        # priced from the menu item (whose own minimum is $0.01).
        validators=[
            MaxValueValidator(Decimal("99999.99")),
            MinValueValidator(Decimal("0.00")),
        ],
        help_text=_("Price per unit in dollars (between $99999-$0.00)"),
    )

    def __str__(self):
        return f"{self.order} {self.menu_item}"

    def save(self, *args, **kwargs):
        if not self.order:
            msg = "Can't save an order item without a parent order."
            raise ValidationError(msg)
        if self.order.order_status != "O":
            msg = (
                "You can't update order items if the order is not in 'Ordered' status."
            )
            raise ValidationError(msg)

        if self.unit_price is None:
            self.unit_price = self.menu_item.price

        return super().save(*args, **kwargs)

    @property
    def price(self):
        item_price = self.unit_price * self.quantity
        customizations_price = sum(
            customization.price for customization in self.customizations.all()
        )
        return item_price + customizations_price


class MachineErrorLog(UUIDModel, AuditModel):
    # Machine-generated rows have no acting user; relax the audit FKs.
    created_by = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="%(app_label)s_%(class)s_created",
        null=True,
        blank=True,
    )
    updated_by = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="%(app_label)s_%(class)s_updated",
        null=True,
        blank=True,
    )
    order = models.ForeignKey(
        Order,
        on_delete=models.CASCADE,
        related_name="machine_errors",
    )
    raspberry_pi = models.ForeignKey(
        "devices.RaspberryPi",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="error_logs",
    )
    error_message = models.TextField()
    is_recoverable = models.BooleanField(null=True, blank=True)

    def __str__(self):
        return f"Error on {self.order} — {self.error_message[:50]}"


class OrderCustomization(
    UUIDModel,
    SlugifiedModel,
    AuditModel,
):
    order_item = models.ForeignKey(
        OrderItem, on_delete=models.SET_NULL, null=True, related_name="customizations"
    )
    customization = models.ForeignKey(
        Customization, on_delete=models.SET_NULL, null=True
    )
    quantity = models.IntegerField(
        default=1,
        validators=[
            MaxValueValidator(100),
            MinValueValidator(1),
        ],
    )
    unit_price = models.DecimalField(
        _("Unit Price"),
        decimal_places=2,
        max_digits=8,
        validators=[
            MaxValueValidator(Decimal("99999.99")),
            MinValueValidator(Decimal("0.00")),
        ],
        help_text=_("Price per unit in dollars (between $99999-$0.00)"),
    )

    @property
    def price(self):
        return self.quantity * self.unit_price

    def __str__(self):
        return f"{self.order_item} {self.customization}"

    def save(self, *args, **kwargs):
        if self.order_item:
            order_item = OrderItem.objects.get(pk=self.order_item.pk)
            if order_item.order.order_status != "O":
                msg = (
                    "You cannot update order customizations if the order is not in "
                    "'Ordered' status."
                )
                raise ValidationError(msg)
        return super().save(*args, **kwargs)
