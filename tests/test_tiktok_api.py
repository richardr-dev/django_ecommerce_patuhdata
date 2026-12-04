"""TikTok Shop Partner API (202309) connector, for TikTok Shop and Tokopedia shops, against a stand-in for TikTok's
API (no real keys yet): signing, connecting a shop (tokens and shop cipher), token refresh, order pull into the
ordinary import (finished orders become sales at the file import's prices), settled income, product matching and
stock push."""
import hashlib
import hmac
import json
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
from apps.channels import tiktok_api
from apps.channels.adapters import ChannelNotReady, adapter_for
from apps.channels.models import ChannelListing, ChannelOrder, ChannelOrderIncome, SalesChannel
from apps.channels.services import pull_one_channel
from apps.shops.models import Store

KEYS = {"TIKTOK_APP_KEY": "app-1", "TIKTOK_APP_SECRET": "secret-1", "TIKTOK_SERVICE_ID": "svc-9"}
D = Decimal


def unit(sku="KOPI", original=15000, seller_discount=1000, **extra):
    return {"id": "li", "sku_id": "sku-1", "seller_sku": sku, "product_name": "Kopi", "sku_name": "250g",
        "original_price": str(original), "sale_price": str(original - seller_discount),
        "seller_discount": str(seller_discount), "platform_discount": "500", "tracking_number": "JX123",
        "shipping_provider_name": "J&T Express", **extra}


def order(order_id, status="COMPLETED", units=2, shipping=9000):
    return {"id": order_id, "status": status, "create_time": 1764547200, "paid_time": 1764547500,
        "recipient_address": {"name": "Sari", "phone_number": "(+62)8***12", "full_address": "Jl. Melati, Surabaya",
            "district_info": [{"address_level_name": "City", "address_name": "Surabaya"}]},
        "payment": {"shipping_fee": str(shipping), "total_amount": "0"},
        "line_items": [unit() for _ in range(units)]}


class FakeTikTok:
    """Answers like the TikTok Shop Partner API: routes on the path, records every call."""

    def __init__(self, orders=(), products=(), statements=(), returns=()):
        self.orders, self.products, self.statements, self.calls = list(orders), list(products), list(statements), []
        self.returns = list(returns)

    def __call__(self, url, *, method="GET", encoded_payload=None, payload=None, headers=None, **kwargs):
        parsed = urlparse(url)
        query = {k: v[0] for k, v in parse_qs(parsed.query).items()}
        body = json.loads(encoded_payload) if encoded_payload else None
        self.calls.append((parsed.path, method, query, body, headers or {}))
        path = parsed.path
        ok = {"code": 0, "message": "Success"}
        if path in (tiktok_api.TOKEN_PATH, tiktok_api.REFRESH_PATH):
            expires = int((timezone.now() + timedelta(days=7)).timestamp())
            return {**ok, "data": {"access_token": "acc-new", "refresh_token": "ref-new",
                "access_token_expire_in": expires}}
        if path == tiktok_api.SHOPS_PATH:
            return {**ok, "data": {"shops": [{"id": "7001", "name": "Toko MY", "region": "MY", "cipher": "c-my"},
                {"id": "7002", "name": "Toko ID", "region": "ID", "cipher": "c-id"}]}}
        if path == tiktok_api.ORDER_SEARCH_PATH:
            return {**ok, "data": {"orders": self.orders, "next_page_token": ""}}
        if path == tiktok_api.PRODUCT_SEARCH_PATH:
            return {**ok, "data": {"products": self.products, "next_page_token": ""}}
        if path == tiktok_api.STATEMENTS_PATH:
            return {**ok, "data": {"statements": self.statements, "next_page_token": ""}}
        if path.startswith("/finance/202309/statements/"):
            return {**ok, "data": {"statement_transactions": [{"type": "ORDER", "order_id": "TT1",
                "settlement_amount": "25000", "platform_commission_amount": "-2500", "transaction_fee_amount": "-600",
                "affiliate_commission_amount": "-1000", "withholding_tax_amount": "-150"}], "next_page_token": ""}}
        if path == tiktok_api.RETURNS_SEARCH_PATH:
            return {**ok, "data": {"return_orders": self.returns, "next_page_token": ""}}
        if path == tiktok_api.WITHDRAWALS_PATH:
            now = int(timezone.now().timestamp()) - 60
            return {**ok, "data": {"withdrawals": [
                {"id": "w1", "type": "WITHDRAW", "amount": "50000", "status": "SUCCESS", "create_time": now},
                {"id": "w2", "type": "WITHDRAW", "amount": "9000", "status": "FAILED", "create_time": now},
                {"id": "w3", "type": "SETTLE", "amount": "25000", "status": "SUCCESS", "create_time": now}],
                "next_page_token": ""}}
        if path.startswith("/product/202309/products/") and path.endswith("/inventory/update"):
            return {**ok, "data": {}}
        return {"code": 40006, "message": f"not found {path}"}


@override_settings(**KEYS)
class TikTokApiTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user("tt-seller")
        self.store = Store.objects.create(owner=self.owner, name="Toko", slug="toko-tt")
        self.kopi = Product.objects.create(store=self.store, name="Kopi", slug="kopi", sku="KOPI", price=15000,
            cost_price=D(9000))
        warehouse = Warehouse.objects.create(store=self.store, name="Gudang", code="G1")
        self.level = InventoryLevel.objects.create(warehouse=warehouse, product=self.kopi, on_hand=10)
        self.channel = SalesChannel.objects.create(store=self.store, platform="tiktok_shop", name="Kopi TikTok")

    def connected(self, channel=None, expires_in=timedelta(days=3)):
        channel = channel or self.channel
        channel.credentials = {"access_token": "acc", "refresh_token": "ref", "shop_cipher": "c-id",
            "expires_at": (timezone.now() + expires_in).isoformat()}
        channel.external_shop_id, channel.connection = "7002", "api"
        channel.save()
        return channel

    def test_signing_follows_tiktok(self):
        params = {"app_key": "app-1", "timestamp": 1764547200, "shop_cipher": "c-id", "page_size": 100,
            "access_token": "never-signed"}
        body = '{"update_time_ge":1}'
        base = "/order/202309/orders/searchapp_keyapp-1page_size100shop_cipherc-idtimestamp1764547200" + body
        expected = hmac.new(b"secret-1", f"secret-1{base}secret-1".encode(), hashlib.sha256).hexdigest()
        self.assertEqual(tiktok_api.sign("/order/202309/orders/search", params, body, "secret-1"), expected)
        query = parse_qs(urlparse(tiktok_api.authorize_url("st-1")).query)
        self.assertEqual((query["service_id"][0], query["state"][0]), ("svc-9", "st-1"))

    def test_the_body_sent_is_the_body_signed(self):
        self.connected()
        fake = FakeTikTok()
        with patch.object(tiktok_api, "request_json", fake):
            tiktok_api.call(self.channel, tiktok_api.ORDER_SEARCH_PATH, method="POST", params={"page_size": 100},
                payload={"update_time_ge": 1, "update_time_lt": 2}, now=1764547200)
        path, _method, query, body, headers = fake.calls[0]
        signed = tiktok_api.sign(path, {k: v for k, v in query.items() if k != "sign"},
            json.dumps(body, separators=(",", ":")), "secret-1")
        self.assertEqual(query["sign"], signed)
        self.assertEqual((query["shop_cipher"], headers["x-tts-access-token"]), ("c-id", "acc"))

    def test_without_keys_it_says_so(self):
        with override_settings(TIKTOK_APP_KEY="", TIKTOK_APP_SECRET=""):
            self.assertFalse(tiktok_api.configured())
            with self.assertRaises(ChannelNotReady):
                tiktok_api.authorize_url("x")

    def test_connect_takes_the_indonesian_shop_and_keeps_tokens_encrypted(self):
        with patch.object(tiktok_api, "request_json", FakeTikTok()):
            tiktok_api.connect(self.channel, "code-1")
        self.channel.refresh_from_db()
        self.assertEqual((self.channel.connection, self.channel.external_shop_id), ("api", "7002"))
        self.assertEqual((self.channel.credentials["access_token"], self.channel.credentials["shop_cipher"]),
            ("acc-new", "c-id"))
        self.assertNotIn("acc-new", self.channel.encrypted_credentials)

    def test_an_expiring_token_is_refreshed_first(self):
        self.connected(expires_in=timedelta(minutes=2))
        fake = FakeTikTok()
        with patch.object(tiktok_api, "request_json", fake):
            self.assertEqual(tiktok_api.access_token(self.channel), "acc-new")
        self.assertEqual(fake.calls[0][0], tiktok_api.REFRESH_PATH)

    def test_an_order_is_priced_like_the_file(self):
        mo = tiktok_api.order_from_api(order("TT1", units=2, shipping=9000))
        self.assertEqual(len(mo.lines), 1)                                   # two units of one SKU, one line
        line = mo.lines[0]
        self.assertEqual((line.sku, line.quantity, line.unit_price), ("KOPI", 2, D(15000)))
        self.assertEqual((mo.discount, mo.shipping_cost, mo.state), (D(2000), D(9000), "completed"))
        self.assertEqual((mo.tracking_number, mo.courier, mo.buyer_name), ("JX123", "J&T Express", "Sari"))
        self.assertEqual(tiktok_api.order_from_api(order("TT2", status="IN_TRANSIT")).state, "shipped")

    def test_pull_imports_finished_orders_for_tiktok_and_tokopedia(self):
        self.connected()
        fake = FakeTikTok(orders=[order("TT1"), order("TT2", status="AWAITING_SHIPMENT"),
            order("TT3", status="UNPAID")])
        with patch.object(tiktok_api, "request_json", fake):
            summary = pull_one_channel(self.channel)
        self.assertEqual(summary["errors"], [])
        self.assertEqual(list(ChannelOrder.objects.values_list("external_order_id", flat=True)), ["TT1"])
        invoice_order = ChannelOrder.objects.get().order
        self.assertEqual((invoice_order.subtotal, invoice_order.discount), (D(30000), D(2000)))
        self.level.refresh_from_db()
        self.assertEqual(self.level.on_hand, 8)
        tokopedia = SalesChannel.objects.create(store=self.store, platform="tokopedia", name="Kopi Tokopedia")
        self.assertIsInstance(adapter_for(tokopedia), tiktok_api.TikTokAdapter)

    def test_settled_income_is_booked_like_the_income_file(self):
        self.connected()
        from apps.accounting.bank import add_bank_account
        self.channel.payout_bank_account = add_bank_account(self.store, name="Saldo TikTok", kind="ewallet")
        self.channel.save()
        released = int(timezone.now().timestamp()) - 3600
        fake = FakeTikTok(orders=[order("TT1", units=2, shipping=0)],
            statements=[{"id": "st-1", "statement_time": released}])
        with patch.object(tiktok_api, "request_json", fake):
            summary = pull_one_channel(self.channel, imported_by=self.owner)
        self.assertEqual(summary["income"]["orders"], 1)
        income = ChannelOrderIncome.objects.get()
        self.assertEqual((income.net_released, income.commission, income.admin_fee, income.affiliate, income.pph22),
            (D(25000), D(2500), D(600), D(1000), D(150)))

    def test_products_are_matched_and_stock_pushed(self):
        self.connected()
        listing = ChannelListing.objects.create(channel=self.channel, product=self.kopi, sku="KOPI")
        fake = FakeTikTok(products=[{"id": "p-1", "skus": [{"id": "s-1", "seller_sku": "KOPI"},
            {"id": "s-2", "seller_sku": "TEH"}]}])
        with patch.object(tiktok_api, "request_json", fake):
            matched, unknown = tiktok_api.match_items(self.channel)
            listing.refresh_from_db()
            adapter_for(self.channel).push_stock(listing, 7)
        self.assertEqual((matched, unknown), (1, ["TEH"]))
        self.assertEqual((listing.external_item_id, listing.external_sku_id), ("p-1", "s-1"))
        path, method, _q, body, _h = fake.calls[-1]
        self.assertEqual((path, method, body), ("/product/202309/products/p-1/inventory/update", "POST",
            {"skus": [{"id": "s-1", "inventory": [{"quantity": 7}]}]}))

    def test_the_channel_page_connects_through_tiktok_and_back(self):
        client = Client()
        client.force_login(self.owner)
        url = reverse("merchant-channel-detail", args=[self.channel.pk])
        page = client.get(url)
        self.assertContains(page, "Hubungkan TikTok Shop")
        reply = client.post(url, {"action": "api_connect"})
        self.assertTrue(reply["Location"].startswith(tiktok_api.AUTHORIZE_URL))
        state = parse_qs(urlparse(reply["Location"]).query)["state"][0]
        self.assertEqual(signing.loads(state, salt="tiktok-connect")["c"], self.channel.pk)
        with patch.object(tiktok_api, "request_json", FakeTikTok()):
            back = client.get(reverse("merchant-tiktok-callback"), {"code": "c1", "state": state})
        self.assertEqual(back.status_code, 302)
        self.channel.refresh_from_db()
        self.assertEqual(self.channel.connection, "api")
        self.assertEqual(client.get(reverse("merchant-tiktok-callback"), {"code": "c1", "state": "bad"}).status_code,
            404)
        self.assertContains(client.get(url), "Sinkron pesanan sekarang")

    def test_withdrawals_from_the_balance_become_transfers_once(self):
        from apps.accounting import bank
        from apps.accounting.models import CashTransaction
        from apps.channels import wallet
        self.connected()
        account = wallet.ensure_wallet(self.channel)
        bca = bank.add_bank_account(self.store, name="BCA", kind="bank")
        self.assertTrue(wallet.api_ready(self.channel))
        today = timezone.localdate()
        with patch.object(tiktok_api, "request_json", FakeTikTok()):
            rows = wallet.plan(self.channel, wallet.from_api(self.channel, today, today))
            self.assertEqual([(r.kind, r.amount, r.status) for r in rows], [("withdrawal", D(-50000), "new")])
            wallet.apply(self.channel, rows, bank_account=bca)
            again = wallet.plan(self.channel, wallet.from_api(self.channel, today, today))
        self.assertEqual([r.status for r in again], ["done"])
        transfer = CashTransaction.objects.get()
        self.assertEqual((transfer.bank_account, transfer.to_bank_account, transfer.total), (account, bca, D(50000)))
        client = Client()
        client.force_login(self.owner)
        self.assertContains(client.get(reverse("merchant-wallet-import", args=[self.channel.pk])),
            "Ambil dari TikTok Shop")

    def test_returns_the_marketplace_finished_are_credited_once(self):
        from apps.tax.models import CreditNote
        self.connected()
        back = [{"return_id": "r1", "order_id": "TT1", "return_status": "RETURN_OR_REFUND_REQUEST_COMPLETE",
                "return_line_items": [{"seller_sku": "KOPI"}]},
            {"return_id": "r2", "order_id": "TT1", "return_status": "RETURN_OR_REFUND_REQUEST_PENDING",
                "return_line_items": [{"seller_sku": "KOPI"}]},       # still argued: not counted
            {"return_id": "r3", "order_id": "TT9", "return_status": "RETURN_OR_REFUND_REQUEST_COMPLETE",
                "return_line_items": [{"seller_sku": "KOPI"}]}]       # never imported: waits
        fake = FakeTikTok(orders=[order("TT1")], returns=back)
        with patch.object(tiktok_api, "request_json", fake):
            summary = pull_one_channel(self.channel, imported_by=self.owner)
            self.assertEqual((summary["returns"]["orders"], summary["returns"]["credited"]), (2, 1))
            pull_one_channel(self.channel, imported_by=self.owner)   # the same return seen again
        note = CreditNote.objects.get()
        self.assertEqual((note.excess_action, note.items.get().quantity), (CreditNote.EXCESS_PLATFORM, 1))
        self.assertEqual(note.items.get().unit_price, D(14000))   # what the buyer paid for the unit
        self.level.refresh_from_db()
        self.assertEqual(self.level.on_hand, 9)                  # 2 sold, 1 back on the shelf
        self.channel.refresh_from_db()
        self.assertIsNotNone(self.channel.last_return_sync_at)
        with patch.object(tiktok_api, "request_json", fake):
            self.assertIsNone(pull_one_channel(self.channel)["returns"])   # the worker waits an hour
