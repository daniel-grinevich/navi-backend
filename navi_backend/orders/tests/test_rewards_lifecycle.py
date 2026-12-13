"""Reward points across pickup, machine failures, refunds and abandoned checkouts.

Stripe is mocked at the client boundary; the machine views and services run
against real commits, as in test_charge_once.
"""

from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest import mock

import pytest
import stripe
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from navi_backend.awards.models import LoyaltySettings
from navi_backend.awards.models import PointsReason
from navi_backend.awards.models import PointsTransaction
from navi_backend.awards.models import UserLoyalty
from navi_backend.awards.services.points_service import process_order
from navi_backend.awards.services.points_service import record_points
from navi_backend.awards.services.promotions import lock_in_promotions
from navi_backend.awards.services.redemption_service import apply_redemptions
from navi_backend.awards.services.redemption_service import reverse_order_redemptions
from navi_backend.awards.services.refund_service import settle_refunded_order
from navi_backend.awards.tests.factories import PromotionFactory
from navi_backend.awards.tests.factories import RewardFactory
from navi_backend.awards.tests.factories import TierFactory
from navi_backend.awards.tests.factories import UserLoyaltyFactory
from navi_backend.devices.tests.factories import NaviPortFactory
from navi_backend.devices.tests.factories import RaspberryPiFactory
from navi_backend.orders.models import Order
from navi_backend.orders.qr import make_qr_token
from navi_backend.orders.services.abandoned_order_service import (
    cancel_abandoned_reward_orders,
)
from navi_backend.orders.services.refund_order_service import RefundOrderService
from navi_backend.orders.tasks import cancel_abandoned_reward_orders_task
from navi_backend.payments.models import EffectiveTaxRate
from navi_backend.payments.services import StripePaymentService
from navi_backend.payments.tests.factories import PaymentFactory
from navi_backend.users.tests.factories import UserFactory

from .factories import OrderFactory
from .factories import OrderItemFactory

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def member(db):
    user = UserFactory(stripe_customer_id="cus_123")
    UserLoyaltyFactory(user=user, balance_points=500, lifetime_points=500)
    return user


@pytest.fixture
def loyalty_settings(db):
    settings = LoyaltySettings.load()
    settings.points_per_dollar = 10
    settings.points_per_order = 0
    settings.save()
    return settings


@pytest.fixture
def pi(db):
    return RaspberryPiFactory(is_connected=True)


@pytest.fixture
def navi_port(pi):
    port = NaviPortFactory(raspberry_pi=pi)
    EffectiveTaxRate.objects.create(
        navi_port=port, rate=Decimal("0.0000"), effective_date=timezone.localdate()
    )
    return port


@pytest.fixture
def machine_client(pi):
    client = APIClient()
    client.credentials(HTTP_X_DEVICE_TOKEN=pi.device_token)
    return client


@pytest.fixture(autouse=True)
def quiet_tasks():
    with (
        mock.patch("navi_backend.payments.tasks.record_stripe_tax_transaction"),
        mock.patch("navi_backend.orders.api.machine_views.create_order_invoice"),
        mock.patch("navi_backend.orders.api.machine_views.process_order_awards"),
        mock.patch("navi_backend.orders.services.fail_order_service.refund_order"),
    ):
        yield


@pytest.fixture
def charge():
    intent = SimpleNamespace(id="pi_123", status="succeeded", amount_received=150)
    with mock.patch("stripe.PaymentIntent.create", return_value=intent) as m:
        yield m


@pytest.fixture
def stripe_refund():
    refund = SimpleNamespace(id="re_123", amount=150, status="succeeded")
    with mock.patch("stripe.Refund.create", return_value=refund) as m:
        yield m


def _reward_order(member, navi_port, *, price="7.50", max_value="6.00", **payment):
    """An order with a 200-point reward. Without ``payment`` it must be free."""
    order = OrderFactory(user=member, navi_port=navi_port, payment=None)
    item = OrderItemFactory(order=order, quantity=1, unit_price=Decimal(price))
    reward = RewardFactory(
        menu_item=item.menu_item, points_cost=200, max_value=Decimal(max_value)
    )
    apply_redemptions(order, member, [(reward, item)])
    if payment:
        order.payment = PaymentFactory(stripe_payment_intent_id=None, **payment)
        order.save(update_fields=["payment"])
    return order


def _balance(user):
    return UserLoyalty.objects.get(user=user).balance_points


def _scan(client, order):
    return client.post(
        reverse("api:machine-order-scan"),
        {"qr_token": make_qr_token(order)},
        format="json",
    )


def _finish(client, order, outcome):
    return client.post(
        reverse("api:machine-order-complete", args=[order.id]),
        {"outcome": outcome, "error_message": "jam"},
        format="json",
    )


READY = {"status": "ready", "stripe_payment_method_id": "pm_saved"}


class TestPickup:
    def test_free_order_is_made_without_stripe(
        self, machine_client, member, navi_port, charge
    ):
        order = _reward_order(member, navi_port, price="5.00")

        assert _scan(machine_client, order).status_code == 200
        assert _finish(machine_client, order, "complete").status_code == 200

        charge.assert_not_called()
        order.refresh_from_db()
        assert order.order_status == "D"

    def test_discounted_order_charges_the_difference(
        self, machine_client, member, navi_port, charge
    ):
        order = _reward_order(member, navi_port, **READY)

        assert _scan(machine_client, order).status_code == 200

        assert charge.call_args.kwargs["amount"] == 150

    def test_staff_can_dispatch_a_free_order(
        self, member, navi_port, charge, admin_user
    ):
        order = _reward_order(member, navi_port, price="5.00")
        client = APIClient()
        client.force_authenticate(admin_user)

        resp = client.post(
            f"/api/orders/{order.id}/dispatch/",
            {"naviportId": str(navi_port.pk)},
            format="json",
        )

        assert resp.status_code == 200, resp.data
        charge.assert_not_called()

    def test_empty_order_is_not_free(self, machine_client, member, navi_port):
        order = OrderFactory(user=member, navi_port=navi_port, payment=None)

        assert _scan(machine_client, order).status_code == 402

    def test_order_is_not_free_once_its_points_were_returned(
        self, machine_client, member, navi_port
    ):
        order = _reward_order(member, navi_port, price="5.00")
        reverse_order_redemptions([order.pk])

        assert _scan(machine_client, order).status_code == 402


class TestMachineFailure:
    def test_free_order_returns_points(self, machine_client, member, navi_port):
        order = _reward_order(member, navi_port, price="5.00")
        _scan(machine_client, order)
        assert _balance(member) == 300

        assert _finish(machine_client, order, "error").status_code == 200

        assert _balance(member) == 500

    def test_charged_order_returns_points_and_money(
        self, machine_client, member, navi_port, charge, stripe_refund
    ):
        order = _reward_order(member, navi_port, **READY)
        _scan(machine_client, order)

        assert _finish(machine_client, order, "error").data["refunded"] is True

        assert _balance(member) == 500


class TestRefundAfterCompletion:
    @pytest.fixture
    def completed(self, member, navi_port, loyalty_settings):
        """$1.50 paid: 15 base + 15 bonus points, on top of 300 left."""
        PromotionFactory()
        order = _reward_order(
            member,
            navi_port,
            status="succeeded",
        )
        order.payment.stripe_payment_intent_id = "pi_123"
        order.payment.save()
        lock_in_promotions(order)
        order.order_status = "D"
        order.save()
        process_order(order)
        assert _balance(member) == 330
        return order

    def test_refund_settles_points_both_ways(self, completed, member, stripe_refund):
        RefundOrderService.refund(completed.pk, "bad drink")

        loyalty = UserLoyalty.objects.get(user=member)
        assert loyalty.balance_points == 500
        assert loyalty.lifetime_points == 500
        assert loyalty.orders_completed == 0
        assert loyalty.total_spent == Decimal("0.00")

        settle_refunded_order(completed)  # e.g. Stripe's webhook for the same refund
        assert _balance(member) == 500

    def test_dashboard_refund_settles_points(self, completed, member):
        StripePaymentService.handle_webhook_event(
            {
                "type": "charge.refunded",
                "data": {
                    "object": {
                        "payment_intent": "pi_123",
                        "refunded": True,
                        "amount_refunded": 150,
                    }
                },
            }
        )

        assert _balance(member) == 500

    def test_partial_dashboard_refund_leaves_points(self, completed, member):
        StripePaymentService.handle_webhook_event(
            {
                "type": "charge.refunded",
                "data": {
                    "object": {
                        "payment_intent": "pi_123",
                        "refunded": False,
                        "amount_refunded": 50,
                    }
                },
            }
        )

        assert _balance(member) == 330

    def test_balance_stops_at_zero(self, member, navi_port, loyalty_settings):
        order = OrderFactory(user=member, navi_port=navi_port, order_status="O")
        OrderItemFactory(order=order, quantity=1, unit_price=Decimal("10.00"))
        order.order_status = "D"
        order.save()
        process_order(order)
        loyalty = UserLoyalty.objects.get(user=member)
        record_points(loyalty, -560, PointsReason.ADJUSTMENT)

        settle_refunded_order(order)

        assert _balance(member) == 0
        entry = PointsTransaction.objects.get(reason=PointsReason.ORDER_REVERSAL)
        assert entry.points == -40
        assert "60 already spent" in entry.note

    def test_tier_reached_only_by_the_refunded_order_is_undone(
        self, member, navi_port, loyalty_settings
    ):
        silver = TierFactory(name="Silver", threshold_points=400)
        TierFactory(name="Gold", threshold_points=600)
        order = OrderFactory(user=member, navi_port=navi_port, order_status="O")
        OrderItemFactory(order=order, quantity=1, unit_price=Decimal("10.00"))
        order.order_status = "D"
        order.save()
        with mock.patch("navi_backend.awards.tasks.send_tier_reached_email") as email:
            process_order(order)
            assert UserLoyalty.objects.get(user=member).current_tier.name == "Gold"
            settle_refunded_order(order)

        assert UserLoyalty.objects.get(user=member).current_tier == silver
        email.delay.assert_called_once()  # for Gold; never for moving down

    def test_order_refunded_before_awards_ran_earns_nothing(
        self, member, navi_port, loyalty_settings
    ):
        order = OrderFactory(user=member, navi_port=navi_port)
        OrderItemFactory(order=order, quantity=1, unit_price=Decimal("10.00"))
        order.order_status = "D"  # what the queued task still has in memory
        Order.objects.filter(pk=order.pk).update(order_status="C")

        assert process_order(order) is None
        assert _balance(member) == 500


class TestAbandonedCheckout:
    def _abandon(self, member, navi_port, status="requires_setup", minutes=31):
        order = _reward_order(member, navi_port, status=status)
        Order.objects.filter(pk=order.pk).update(
            created_at=timezone.now() - timedelta(minutes=minutes)
        )
        return order

    def test_cancels_and_returns_points(self, member, navi_port):
        order = self._abandon(member, navi_port)

        with mock.patch("stripe.SetupIntent.cancel") as cancel:
            assert cancel_abandoned_reward_orders_task() == 1

        cancel.assert_called_once_with(order.payment.stripe_setup_intent_id)
        order.refresh_from_db()
        assert order.order_status == "C"
        assert order.cancel_reason
        assert _balance(member) == 500

    @pytest.mark.parametrize(
        ("status", "minutes"), [("requires_setup", 5), ("ready", 600)]
    )
    def test_leaves_recent_and_paid_orders(self, member, navi_port, status, minutes):
        self._abandon(member, navi_port, status, minutes)

        with mock.patch("stripe.SetupIntent.cancel") as cancel:
            assert cancel_abandoned_reward_orders() == 0

        cancel.assert_not_called()
        assert _balance(member) == 300

    @pytest.mark.parametrize(
        ("at_stripe", "cancelled"), [("succeeded", 0), ("canceled", 1)]
    )
    def test_trusts_stripe_when_the_webhook_is_missing(
        self, member, navi_port, at_stripe, cancelled
    ):
        self._abandon(member, navi_port)

        with (
            mock.patch(
                "stripe.SetupIntent.cancel",
                side_effect=stripe.error.InvalidRequestError("no", None),
            ),
            mock.patch(
                "stripe.SetupIntent.retrieve",
                return_value=SimpleNamespace(status=at_stripe),
            ),
        ):
            assert cancel_abandoned_reward_orders() == cancelled

        assert _balance(member) == (500 if cancelled else 300)

    def test_one_stripe_failure_does_not_block_the_rest(self, member, navi_port):
        self._abandon(member, navi_port)
        self._abandon(member, navi_port)

        with mock.patch(
            "stripe.SetupIntent.cancel",
            side_effect=[stripe.error.APIConnectionError("down"), mock.DEFAULT],
        ):
            assert cancel_abandoned_reward_orders() == 1

        assert _balance(member) == 300
