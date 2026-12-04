"""Shopee Open Platform connector against a stand-in for Shopee's API (no real keys yet): signing, connecting a
shop, token refresh, order pull into the ordinary import (finished orders become sales, in-progress ones
wait), product matching and stock push."""
import hashlib
import hmac
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

from django.contrib.auth.models import User
from django.core import signing
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.catalog.models import InventoryLevel, Product, Warehouse
from apps.channels import shopee_api
from apps.channels.adapters import ChannelNotReady
from apps.channels.models import ChannelListing, ChannelOrder, SalesChannel
from apps.channels.services import pull_one_channel
from apps.shops.models import Store

KEYS = {"SHOPEE_PARTNER_ID": "1000001", "SHOPEE_PARTNER_KEY": "test-key", "SHOPEE_API_HOST": "https://shopee.test"}


def detail(order_sn, status="COMPLETED", sku="KOPI", quantity=2, price=15000, total=42000):
    return {"order_sn": order_sn, "order_status": status, "create_time": 1764547200, "pay_time": 1764547500,
        "buyer_username": "budi123", "total_amount": total, "shipping_carrier": "SPX Express",
        "recipient_address": {"name": "Budi", "phone": "******12", "full_address": "Jl. Mawar, Bandung",
            "city": "Bandung", "state": "Jawa Barat"},
        "package_list": [{"tracking_number": "SPX123"}],
        "item_list": [{"item_name": "Kopi", "item_sku": sku, "model_sku": "", "model_name": "",
            "model_quantity_purchased": quantity, "model_discounted_price": price}]}


class FakeShopee:
    """Answers like Shopee API v2: routes on the path, records every call."""

    def __init__(self, orders=(), items=()):
        self.orders, self.items, self.calls = list(orders), list(items), []
        self.escrows, self.returns = [], []

    def __call__(self, url, *, method="GET", payload=None, **kwargs):
        parsed = urlparse(url)
        query = {k: v[0] for k, v in parse_qs(parsed.query).items()}
        self.calls.append((parsed.path, method, query, payload))
        path = parsed.path
        if path in (shopee_api.TOKEN_PATH, shopee_api.REFRESH_PATH):
            return {"access_token": "acc-new", "refresh_token": "ref-new", "expire_in": 14400}
        if path == shopee_api.ORDER_LIST_PATH:
            return {"response": {"order_list": [{"order_sn": o["order_sn"]} for o in self.orders], "more": False}}
        if path == shopee_api.ORDER_DETAIL_PATH:
            wanted = query["order_sn_list"].split(",")
            return {"response": {"order_list": [o for o in self.orders if o["order_sn"] in wanted]}}
        if path == shopee_api.ITEM_LIST_PATH:
            return {"response": {"item": [{"item_id": i["item_id"]} for i in self.items], "has_next_page": False}}
        if path == shopee_api.ITEM_INFO_PATH:
            return {"response": {"item_list": self.items}}
        if path == shopee_api.ESCROW_LIST_PATH:
            low, high = int(query["release_time_from"]), int(query["release_time_to"])
            return {"response": {"escrow_list": [e for e in self.escrows if low <= e["escrow_release_time"] < high],
                "more": False}}
        if path == shopee_api.ESCROW_DETAIL_PATH:
            return {"response": {"order_sn": query["order_sn"], "order_income": {"escrow_amount": 36500,
                "commission_fee": 2400, "service_fee": 1500, "seller_transaction_fee": 1400,
                "withholding_tax": 200}}}
        if path == shopee_api.RETURN_LIST_PATH:
            return {"response": {"return": self.returns, "more": False}}   # every window answers the same rows
        if path == shopee_api.UPDATE_STOCK_PATH:
            return {"response": {"failure_list": [], "success_list": [{"model_id": 0}]}}
        return {"error": "error_not_found", "message": path}


@override_settings(**KEYS)
class ShopeeApiTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user("seller")
        self.store = Store.objects.create(owner=self.owner, name="Toko", slug="toko")
        self.kopi = Product.objects.create(store=self.store, name="Kopi", slug="kopi", sku="KOPI", price=15000,
            cost_price=Decimal(9000))
        warehouse = Warehouse.objects.create(store=self.store, name="Gudang", code="G1")
        self.level = InventoryLevel.objects.create(warehouse=warehouse, product=self.kopi, on_hand=10)
        self.channel = SalesChannel.objects.create(store=self.store, platform="shopee", name="Toko Shopee")

    def connected(self, expires_in=timedelta(hours=3)):
        self.channel.credentials = {"access_token": "acc", "refresh_token": "ref",
            "expires_at": (timezone.now() + expires_in).isoformat()}
        self.channel.external_shop_id, self.channel.connection = "555", "api"
        self.channel.save()

    def test_signing_follows_shopee(self):
        base = "1000001/api/v2/order/get_order_list1764547200acc555"
        expected = hmac.new(b"test-key", base.encode(), hashlib.sha256).hexdigest()
        self.assertEqual(shopee_api.sign("/api/v2/order/get_order_list", 1764547200, "acc", "555"), expected)
        url = shopee_api.auth_url("https://commerce.test/cb/")
        query = parse_qs(urlparse(url).query)
        self.assertEqual((query["partner_id"][0], query["redirect"][0]), ("1000001", "https://commerce.test/cb/"))

    def test_without_keys_it_says_so(self):
        with override_settings(SHOPEE_PARTNER_ID="", SHOPEE_PARTNER_KEY=""):
            self.assertFalse(shopee_api.configured())
            with self.assertRaises(ChannelNotReady):
                shopee_api.auth_url("https://x/")

    def test_connect_keeps_the_tokens_encrypted(self):
        fake = FakeShopee()
        with patch.object(shopee_api, "request_json", fake):
            shopee_api.connect(self.channel, "code-1", "555")
        self.channel.refresh_from_db()
        self.assertEqual((self.channel.connection, self.channel.external_shop_id), ("api", "555"))
        self.assertEqual(self.channel.credentials["access_token"], "acc-new")
        self.assertNotIn("acc-new", self.channel.encrypted_credentials)
        self.assertEqual(fake.calls[0][3], {"code": "code-1", "shop_id": 555, "partner_id": 1000001})

    def test_an_expiring_token_is_refreshed_first(self):
        self.connected(expires_in=timedelta(minutes=1))
        fake = FakeShopee()
        with patch.object(shopee_api, "request_json", fake):
            self.assertEqual(shopee_api.access_token(self.channel), "acc-new")
        self.assertEqual(fake.calls[0][0], shopee_api.REFRESH_PATH)

    def test_order_detail_becomes_a_marketplace_order(self):
        order = shopee_api.order_from_detail(detail("2512A", total=42000))   # 2 x 15.000 + ongkir 12.000
        self.assertEqual((order.external_id, order.state, order.total), ("2512A", "completed", Decimal(42000)))
        self.assertEqual((order.shipping_cost, order.tracking_number, order.courier), (Decimal(12000), "SPX123",
            "SPX Express"))
        voucher = shopee_api.order_from_detail(detail("2512B", total=27000))  # 3.000 voucher off the lines
        self.assertEqual((voucher.discount, voucher.total), (Decimal(3000), Decimal(27000)))

    def test_pull_imports_finished_orders_and_leaves_the_rest_for_later(self):
        self.connected()
        fake = FakeShopee(orders=[detail("DONE"), detail("PACKING", status="READY_TO_SHIP"),
            detail("UNPAID1", status="UNPAID")])
        with patch.object(shopee_api, "request_json", fake):
            summary = pull_one_channel(self.channel)
        self.assertEqual(summary["errors"], [])
        self.assertEqual(list(ChannelOrder.objects.values_list("external_order_id", flat=True)), ["DONE"])
        self.level.refresh_from_db()
        self.assertEqual(self.level.on_hand, 8)                      # the finished order took its stock
        self.channel.refresh_from_db()
        self.assertIsNotNone(self.channel.last_order_sync_at)
        detail_call = next(c for c in fake.calls if c[0] == shopee_api.ORDER_DETAIL_PATH)
        self.assertEqual((detail_call[2]["access_token"], detail_call[2]["shop_id"]), ("acc", "555"))

    def test_accepted_returns_are_credited_once(self):
        from apps.tax.models import CreditNote
        self.connected()
        fake = FakeShopee(orders=[detail("DONE")])
        fake.returns = [{"return_sn": "R1", "order_sn": "DONE", "status": "ACCEPTED",
            "item": [{"item_sku": "KOPI", "amount": 1}]}]
        with patch.object(shopee_api, "request_json", fake):
            summary = pull_one_channel(self.channel, imported_by=self.owner)
            pull_one_channel(self.channel, imported_by=self.owner)
        self.assertEqual(summary["returns"], {"orders": 1, "credited": 1, "errors": []})
        self.assertEqual(CreditNote.objects.get().items.get().quantity, 1)   # windows overlap; counted once
        self.level.refresh_from_db()
        self.assertEqual(self.level.on_hand, 9)

    def test_products_are_matched_and_stock_is_pushed(self):
        from apps.channels.services import match_listings, push_stock_updates
        self.connected()
        match_listings(self.channel)
        fake = FakeShopee(items=[{"item_id": 77, "item_sku": "KOPI", "has_model": False},
            {"item_id": 78, "item_sku": "BELUM-ADA", "has_model": False}])
        with patch.object(shopee_api, "request_json", fake):
            matched, unknown = shopee_api.match_items(self.channel)
            push_stock_updates()
        self.assertEqual((matched, unknown), (1, ["BELUM-ADA"]))
        listing = ChannelListing.objects.get(sku="KOPI")
        self.assertEqual((listing.external_item_id, listing.last_pushed_stock), ("77", 10))
        push = next(c for c in fake.calls if c[0] == shopee_api.UPDATE_STOCK_PATH)
        self.assertEqual(push[3], {"item_id": 77, "stock_list": [{"model_id": 0, "seller_stock": [{"stock": 10}]}]})

    def test_connect_button_and_callback(self):
        client = Client()
        client.force_login(self.owner)
        url = reverse("merchant-channel-detail", args=[self.channel.id])
        page = client.get(url)
        self.assertContains(page, "Hubungkan Shopee")
        reply = client.post(url, {"action": "shopee_connect"})
        self.assertTrue(reply["Location"].startswith("https://shopee.test/api/v2/shop/auth_partner"))
        state = parse_qs(urlparse(parse_qs(urlparse(reply["Location"]).query)["redirect"][0]).query)["state"][0]
        with patch.object(shopee_api, "request_json", FakeShopee()):
            back = client.get(reverse("merchant-shopee-callback"), {"state": state, "code": "c", "shop_id": "555"})
        self.assertEqual(back.status_code, 302)
        self.channel.refresh_from_db()
        self.assertEqual(self.channel.connection, "api")
        self.assertContains(client.get(url), "Sinkron pesanan sekarang")

    def test_a_forged_state_is_refused(self):
        client = Client()
        client.force_login(self.owner)
        other = signing.dumps({"c": self.channel.id, "s": self.store.id}, salt="something-else")
        self.assertEqual(client.get(reverse("merchant-shopee-callback"), {"state": other, "code": "c",
            "shop_id": "1"}).status_code, 404)
        intruder = User.objects.create_user("intruder")
        Store.objects.create(owner=intruder, name="Lain", slug="lain")
        client.force_login(intruder)
        good = signing.dumps({"c": self.channel.id, "s": self.store.id}, salt="shopee-connect")
        self.assertIn(client.get(reverse("merchant-shopee-callback"), {"state": good, "code": "c",
            "shop_id": "1"}).status_code, (403, 404))
        self.channel.refresh_from_db()
        self.assertEqual(self.channel.connection, "csv")

    def test_released_money_books_fees_pph22_and_the_payout(self):
        from apps.accounting.bank import add_bank_account
        from apps.accounting.models import Payout
        from apps.channels.models import ChannelOrderIncome
        self.connected()
        bank = add_bank_account(self.store, name="BCA Toko")
        self.channel.payout_bank_account = bank
        self.channel.save(update_fields=["payout_bank_account"])
        fake = FakeShopee(orders=[detail("DONE")])          # buyer paid 42.000
        released = int((timezone.now() - timedelta(days=1)).timestamp())
        fake.escrows = [{"order_sn": "DONE", "payout_amount": 36500, "escrow_release_time": released}]
        with patch.object(shopee_api, "request_json", fake):
            summary = pull_one_channel(self.channel, imported_by=self.owner)
        self.assertEqual(summary["income"]["orders"], 1, summary["income"])
        income = ChannelOrderIncome.objects.get(channel_order__external_order_id="DONE")
        self.assertEqual((income.commission, income.service_fee, income.admin_fee, income.pph22, income.net_released),
            (Decimal(2400), Decimal(1500), Decimal(1400), Decimal(200), Decimal(36500)))
        payout = Payout.objects.get(store=self.store)
        self.assertEqual((payout.net, payout.bank_account), (Decimal(36500), bank))
        with patch.object(shopee_api, "request_json", fake):  # the overlap reads it again: nothing doubles
            pull_one_channel(self.channel, imported_by=self.owner)
        self.assertEqual(Payout.objects.filter(store=self.store).count(), 1)

    def test_without_a_payout_account_the_income_waits(self):
        self.connected()
        fake = FakeShopee(orders=[detail("DONE")])
        with patch.object(shopee_api, "request_json", fake):
            summary = pull_one_channel(self.channel)
        self.assertIn("rekening", summary["income"]["waiting"])
        self.assertFalse(any(c[0] == shopee_api.ESCROW_LIST_PATH for c in fake.calls))

    def test_an_order_in_progress_holds_stock_until_it_is_finished_or_cancelled(self):
        from apps.channels.models import MarketplaceHold
        self.connected()
        fake = FakeShopee(orders=[detail("PACK1", status="READY_TO_SHIP", quantity=3),
            detail("PACK2", status="SHIPPED", quantity=2)])
        with patch.object(shopee_api, "request_json", fake):
            summary = pull_one_channel(self.channel)
        self.level.refresh_from_db()
        self.assertEqual((summary["held"], self.level.on_hand, self.level.reserved), (5, 10, 5))
        self.assertEqual(self.kopi.available_stock, 5)        # another channel sees only what is free
        self.assertFalse(ChannelOrder.objects.exists())       # no sale yet
        fake.orders = [detail("PACK1", status="COMPLETED", quantity=3), detail("PACK2", status="CANCELLED",
            quantity=2)]
        with patch.object(shopee_api, "request_json", fake):
            pull_one_channel(self.channel)
        self.level.refresh_from_db()
        self.assertEqual((self.level.on_hand, self.level.reserved), (7, 0))   # 3 sold, 2 given back
        self.assertFalse(MarketplaceHold.objects.exists())
        with patch.object(shopee_api, "request_json", fake):  # pulling again changes nothing
            pull_one_channel(self.channel)
        self.level.refresh_from_db()
        self.assertEqual((self.level.on_hand, self.level.reserved), (7, 0))


class ShopeeReturnListTests(TestCase):
    def test_only_accepted_returns_count_per_order_and_sku(self):
        rows = [{"return_sn": "R1", "order_sn": "A1", "status": "ACCEPTED",
                "item": [{"variation_sku": "KOPI-01", "item_sku": "KOPI", "amount": 2}]},
            {"return_sn": "R2", "order_sn": "A1", "status": "COMPLETED", "item": [{"item_sku": "TEH", "amount": 1}]},
            {"return_sn": "R3", "order_sn": "A2", "status": "REQUESTED", "item": [{"item_sku": "TEH", "amount": 1}]},
            {"return_sn": "R4", "order_sn": "A3", "status": "CANCELLED", "item": [{"item_sku": "TEH", "amount": 1}]}]
        self.assertEqual(shopee_api.returned_units(rows), {"A1": {"KOPI-01": 2, "TEH": 1}})
