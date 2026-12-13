"""Checkout with rewards: capped discounts, $0 orders, refunds on cancellation."""

from decimal import Decimal
from unittest import mock

import pytest
from rest_framework.test import APIClient

from navi_backend.awards.models import RedemptionStatus
from navi_backend.awards.models import RewardRedemption
from navi_backend.awards.models import UserLoyalty
from navi_backend.awards.tests.factories import PromotionFactory
from navi_backend.awards.tests.factories import RewardFactory
from navi_backend.awards.tests.factories import UserLoyaltyFactory
from navi_backend.devices.tests.factories import NaviPortFactory
from navi_backend.menu.tests.factories import MenuItemFactory
from navi_backend.orders.models import Order
from navi_backend.users.tests.factories import UserFactory

pytestmark = pytest.mark.django_db


@pytest.fixture
def member(user):
    UserLoyaltyFactory(user=user, balance_points=500, lifetime_points=500)
    return user


@pytest.fixture
def member_client(member):
    client = APIClient()
    client.force_authenticate(user=member)
    return client


@pytest.fixture
def stripe_mock():
    with mock.patch("navi_backend.payments.services.stripe") as stripe:
        stripe.Customer.create.return_value = mock.Mock(id="cus_test")
        stripe.SetupIntent.create.return_value = mock.Mock(
            id="seti_test_rewards",
            client_secret="secret_123",
        )
        yield stripe


def _place_order(client, menu_item, reward=None):
    port = NaviPortFactory()
    item = {"menu_item": str(menu_item.id), "quantity": 1}
    if reward is not None:
        item["reward"] = str(reward.id)
    return client.post(
        "/api/orders/", {"items": [item], "navi_port": str(port.pk)}, format="json"
    )


def _balance(user):
    return UserLoyalty.objects.get(user=user).balance_points


class TestCheckoutWithRewards:
    def test_reward_capped_at_max_value_charges_the_difference(
        self, member, member_client, stripe_mock
    ):
        latte = MenuItemFactory(status="A", price=Decimal("7.50"))
        reward = RewardFactory(
            menu_item=latte, points_cost=200, max_value=Decimal("6.00")
        )

        resp = _place_order(member_client, latte, reward)

        assert resp.status_code == 201, resp.data
        stripe_mock.SetupIntent.create.assert_called_once()
        assert resp.data["client_secret"] == "secret_123"
        order = resp.data["order"]
        assert Decimal(str(order["price"])) == Decimal("1.50")
        assert Decimal(str(order["subtotal"])) == Decimal("7.50")
        assert Decimal(str(order["discount_total"])) == Decimal("6.00")
        assert str(order["redemptions"][0]["reward"]) == str(reward.id)
        assert _balance(member) == 300

    def test_fully_covered_order_skips_stripe(self, member, member_client, stripe_mock):
        espresso = MenuItemFactory(status="A", price=Decimal("4.00"))
        reward = RewardFactory(menu_item=espresso, max_value=Decimal("6.00"))

        resp = _place_order(member_client, espresso, reward)

        assert resp.status_code == 201, resp.data
        stripe_mock.SetupIntent.create.assert_not_called()
        assert resp.data["client_secret"] is None
        order = Order.objects.get(pk=resp.data["order"]["id"])
        assert order.payment is None
        assert order.price == Decimal("0.00")
        order.is_dispatchable()  # no payment needed for a $0 order
        assert Decimal(str(resp.data["order"]["total"])) == Decimal("0.00")

    def test_leftover_below_stripe_minimum_is_waived(
        self, member, member_client, stripe_mock
    ):
        drink = MenuItemFactory(status="A", price=Decimal("6.30"))
        reward = RewardFactory(
            menu_item=drink, points_cost=200, max_value=Decimal("6.00")
        )

        resp = _place_order(member_client, drink, reward)

        assert resp.status_code == 201, resp.data
        stripe_mock.SetupIntent.create.assert_not_called()
        assert resp.data["client_secret"] is None
        order = Order.objects.get(pk=resp.data["order"]["id"])
        assert order.payment is None
        assert order.price == Decimal("0.00")
        assert RewardRedemption.objects.get().discount_amount == Decimal("6.30")
        assert _balance(member) == 300

    def test_order_below_stripe_minimum_without_rewards_is_rejected(
        self, member, member_client, stripe_mock
    ):
        cheap = MenuItemFactory(status="A", price=Decimal("0.30"))

        resp = _place_order(member_client, cheap)

        assert resp.status_code == 400
        assert "price" in resp.data["error"]["message"]
        assert not Order.objects.exists()
        stripe_mock.SetupIntent.create.assert_not_called()

    def test_not_enough_points_rejects_the_whole_order(self, user, stripe_mock):
        UserLoyaltyFactory(user=user, balance_points=50)
        client = APIClient()
        client.force_authenticate(user=user)
        latte = MenuItemFactory(status="A", price=Decimal("5.00"))
        reward = RewardFactory(menu_item=latte, points_cost=200)

        resp = _place_order(client, latte, reward)

        assert resp.status_code == 400
        assert "rewards" in resp.data["error"]["message"]
        assert not Order.objects.exists()
        stripe_mock.SetupIntent.create.assert_not_called()
        assert _balance(user) == 50

    def test_order_without_rewards_is_unchanged(
        self, member, member_client, stripe_mock
    ):
        latte = MenuItemFactory(status="A", price=Decimal("5.00"))

        resp = _place_order(member_client, latte)

        assert resp.status_code == 201, resp.data
        stripe_mock.SetupIntent.create.assert_called_once()
        assert resp.data["order"]["redemptions"] == []

    @pytest.mark.parametrize("payload", [{}, {"items": []}])
    def test_order_without_items_is_rejected(self, member_client, stripe_mock, payload):
        payload = {**payload, "navi_port": str(NaviPortFactory().pk)}

        resp = member_client.post("/api/orders/", payload, format="json")

        assert resp.status_code == 400
        assert "items" in resp.data["error"]["message"]
        assert not Order.objects.exists()

    def test_live_promotions_are_locked_in(self, member, member_client, stripe_mock):
        promotion = PromotionFactory()
        PromotionFactory(status="I")

        resp = _place_order(
            member_client, MenuItemFactory(status="A", price=Decimal("5.00"))
        )

        order = Order.objects.get(pk=resp.data["order"]["id"])
        assert [row.promotion for row in order.live_promotions.all()] == [promotion]


class TestRefundsOnCancellation:
    def _order_with_reward(self, client):
        latte = MenuItemFactory(status="A", price=Decimal("7.50"))
        reward = RewardFactory(menu_item=latte, points_cost=200)
        resp = _place_order(client, latte, reward)
        assert resp.status_code == 201, resp.data
        return Order.objects.get(pk=resp.data["order"]["id"])

    def test_customer_cancel_refunds_points(self, member, member_client, stripe_mock):
        order = self._order_with_reward(member_client)
        assert _balance(member) == 300

        with mock.patch(
            "navi_backend.orders.api.views.cancel_stripe_setup_intent"
        ) as task:
            resp = member_client.put(f"/api/orders/{order.id}/cancel_order/")

        assert resp.status_code == 200
        task.apply_async.assert_called_once()
        assert _balance(member) == 500
        assert RewardRedemption.objects.get().status == RedemptionStatus.REVERSED

    def test_staff_setting_the_status_to_cancelled_refunds_points(
        self, member, member_client, stripe_mock
    ):
        order = self._order_with_reward(member_client)
        staff = APIClient()
        staff.force_authenticate(UserFactory(is_staff=True))

        resp = staff.patch(
            f"/api/orders/{order.id}/", {"order_status": "C"}, format="json"
        )

        assert resp.status_code == 200, resp.data
        assert _balance(member) == 500

    def test_cancel_losing_the_race_to_a_machine_changes_nothing(
        self, member, member_client, stripe_mock
    ):
        order = self._order_with_reward(member_client)

        def claimed_meanwhile(self):
            Order.objects.filter(pk=order.pk).update(order_status="S")

        with (
            mock.patch.object(Order, "is_cancelable", claimed_meanwhile),
            mock.patch("navi_backend.orders.api.views.cancel_stripe_setup_intent") as t,
        ):
            resp = member_client.put(f"/api/orders/{order.id}/cancel_order/")

        assert resp.status_code == 400
        t.apply_async.assert_not_called()
        order.refresh_from_db()
        assert order.order_status == "S"
        assert _balance(member) == 300

    @pytest.mark.parametrize("target", ["order", "item"])
    def test_staff_delete_returns_points(
        self, member, member_client, stripe_mock, target
    ):
        order = self._order_with_reward(member_client)
        staff = APIClient()
        staff.force_authenticate(UserFactory(is_staff=True))
        url = f"/api/orders/{order.id}/"
        if target == "item":
            url += f"items/{order.items.get().id}/"

        assert staff.delete(url).status_code == 204

        assert not RewardRedemption.objects.exists()
        assert _balance(member) == 500

    def test_deleting_a_completed_order_keeps_points_spent(
        self, member, member_client, stripe_mock
    ):
        order = self._order_with_reward(member_client)
        Order.objects.filter(pk=order.pk).update(order_status="D")
        staff = APIClient()
        staff.force_authenticate(UserFactory(is_staff=True))

        assert staff.delete(f"/api/orders/{order.id}/").status_code == 204

        assert _balance(member) == 300
