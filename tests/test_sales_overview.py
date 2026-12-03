"""The all-channel sales report adds up the same orders the stock and ledger use."""
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone

from apps.catalog.models import InventoryLevel, Product, Warehouse
from apps.channels.reporting import sales_report
from apps.orders.models import Order, OrderItem
from apps.settlements.models import ConsignmentPartner
from apps.shops.models import Customer, Store


class OverviewTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user("report-owner")
        self.store = Store.objects.create(owner=self.owner, name="Toko", slug="toko-laporan")
        gudang = Warehouse.objects.create(store=self.store, name="G", code="G1")
        self.kopi = Product.objects.create(store=self.store, name="Kopi", slug="kopi", sku="KOPI",
            price=50000, cost_price=Decimal(20000), ab_shop_price=Decimal(35000))
        InventoryLevel.objects.create(warehouse=gudang, product=self.kopi, on_hand=100)
        self.today = timezone.localdate()
        self.n = 0

    def order(self, channel, status="completed", quantity=2, discount=0, shipping=0, **extra):
        self.n += 1
        subtotal = Decimal(50000) * quantity
        order = Order.objects.create(store=self.store, channel=channel, status=status,
            customer_name="B", phone="-", shipping_address="-", subtotal=subtotal,
            discount=Decimal(discount), shipping_cost=Decimal(shipping),
            total=subtotal - Decimal(discount) + Decimal(shipping),
            idempotency_key=f"r-{self.n}", **extra)
        OrderItem.objects.create(order=order, product=self.kopi, name="Kopi", sku="KOPI",
            unit_price=Decimal(50000), quantity=quantity, line_total=subtotal,
            unit_cost=Decimal(20000))
        return order

    def report(self, **kwargs):
        return sales_report(self.store, self.today, self.today, **kwargs)

    def by_channel(self, report):
        return {row["channel"]: row for row in report["channels"]}

    def test_channels_are_compared_side_by_side(self):
        self.order("shopee", discount=10000, shipping=5000)
        self.order("shopee")
        self.order("tiktok_shop", quantity=1)

        rows = self.by_channel(self.report())

        shopee = rows["shopee"]
        self.assertEqual((shopee["orders"], shopee["gross"], shopee["discount"],
            shopee["net_sales"], shopee["shipping"]), (2, Decimal(200000), Decimal(10000),
            Decimal(190000), Decimal(5000)))
        self.assertEqual((shopee["cogs"], shopee["margin"]), (Decimal(80000), Decimal(110000)))
        self.assertEqual(rows["tiktok_shop"]["net_sales"], Decimal(50000))

    def test_cancelled_and_returned_orders_are_not_sales(self):
        self.order("shopee")
        self.order("shopee", status="cancelled")
        self.order("shopee", status="returned")
        self.order("shopee", status="pending")  # unpaid: not in the report at all

        row = self.by_channel(self.report())["shopee"]

        self.assertEqual((row["orders"], row["net_sales"]), (1, Decimal(100000)))
        self.assertEqual((row["cancelled_count"], row["return_count"]), (1, 1))
        self.assertEqual(row["returns"], Decimal(100000))
        # One sale, one cancellation, one return: two of three did not stick.
        self.assertEqual(row["cancel_pct"], Decimal("66.7"))

    def test_mitra_sales_are_valued_at_the_mitra_price(self):
        partner = ConsignmentPartner.objects.create(store=self.store, name="Mitra Jaya")
        self.order("abshop", order_type="reseller_sell_through", consignment_partner=partner,
            quantity=2)

        row = self.by_channel(self.report())["abshop"]

        self.assertEqual(row["net_sales"], Decimal(70000))  # 2 × 35.000, not 2 × 50.000
        self.assertEqual(row["margin"], Decimal(30000))

    def test_marketplace_fees_reduce_the_margin_and_coverage_is_shown(self):
        from apps.channels.models import ChannelOrder, ChannelOrderIncome, SalesChannel
        channel = SalesChannel.objects.create(store=self.store, platform="shopee", name="S")
        first, second = self.order("shopee"), self.order("shopee")
        link = ChannelOrder.objects.create(channel=channel, order=first, external_order_id="S1")
        ChannelOrder.objects.create(channel=channel, order=second, external_order_id="S2")
        ChannelOrderIncome.objects.create(channel_order=link, commission=Decimal(6000),
            voucher=Decimal(4000), net_released=Decimal(90000))

        row = self.by_channel(self.report())["shopee"]

        self.assertEqual((row["fees"], row["fee_orders"], row["fees_known"]), (Decimal(10000), 1,
            False))
        self.assertEqual(row["margin"], Decimal(200000 - 80000 - 10000))

    def test_channel_filter_products_and_customers(self):
        customer = Customer.objects.create(store=self.store, name="Sari")
        self.order("shopee", customer=customer)
        self.order("web")

        report = self.report(channel="shopee")

        self.assertEqual([row["channel"] for row in report["channels"]], ["shopee"])
        self.assertEqual((report["products"][0]["quantity"], report["products"][0]["revenue"]),
            (2, Decimal(100000)))
        self.assertEqual(report["customers"][0]["name"], "Sari")

    def test_page_and_csv(self):
        self.order("shopee")
        self.client.force_login(self.owner)
        url = f"/books/sales/laporan/?store={self.store.id}"

        self.assertContains(self.client.get(url), "Shopee")
        csv = self.client.get(url + "&format=csv")
        self.assertEqual(csv["Content-Type"], "text/csv; charset=utf-8")
        self.assertIn("Shopee,1,100000", csv.content.decode())


class CategoryTests(OverviewTests):
    """Sales per main category and sub-category add up to the report's gross sales and HPP."""

    def setUp(self):
        super().setUp()
        from apps.catalog.models import Category
        sepatu = Category.objects.create(store=self.store, name="Sepatu", slug="sepatu")
        self.sneakers = Category.objects.create(store=self.store, name="Sneakers", slug="sneakers", parent=sepatu)
        self.formal = Category.objects.create(store=self.store, name="Formal", slug="formal", parent=sepatu)
        self.sepatu = sepatu
        self.tas = Category.objects.create(store=self.store, name="Tas", slug="tas")

    def sell(self, name, category, price, quantity=1, cost=Decimal(0), discount=0):
        self.n += 1
        product = Product.objects.create(store=self.store, name=name, slug=f"p{self.n}", sku=f"P{self.n}",
            price=price, cost_price=cost, category=category)
        total = Decimal(price) * quantity
        order = Order.objects.create(store=self.store, channel="shopee", status="completed", customer_name="B",
            phone="-", shipping_address="-", subtotal=total, discount=Decimal(discount),
            total=total - Decimal(discount), idempotency_key=f"c-{self.n}")
        OrderItem.objects.create(order=order, product=product, name=name, sku=product.sku,
            unit_price=Decimal(price), quantity=quantity, line_total=total, unit_cost=cost or None)
        return product

    def test_main_categories_roll_up_their_sub_categories_and_tie_to_the_report(self):
        self.sell("Runner", self.sneakers, 300_000, quantity=2, cost=Decimal(120_000))
        self.sell("Oxford", self.formal, 500_000, cost=Decimal(200_000), discount=50_000)
        self.sell("Sandal", self.sepatu, 100_000, cost=Decimal(40_000))         # straight in the main category
        self.sell("Ransel", self.tas, 250_000, cost=Decimal(100_000))
        self.sell("Bonus", None, 50_000)                                       # no category, no cost price

        report = self.report()
        cats = report["categories"]
        names = [g["name"] for g in cats["rows"]]
        self.assertEqual(names, ["Sepatu", "Tas", "Tanpa kategori"])
        sepatu = cats["rows"][0]
        self.assertEqual((sepatu["units"], sepatu["revenue"], sepatu["cogs"], sepatu["products"]),
            (4, Decimal(1_200_000), Decimal(480_000), 3))
        self.assertEqual([(c["name"], c["revenue"]) for c in sepatu["children"]],
            [("Sneakers", Decimal(600_000)), ("Formal", Decimal(500_000)), ("Langsung di Sepatu", Decimal(100_000))])
        self.assertEqual(sepatu["share"], Decimal("80.0"))   # of 1.500.000 gross
        self.assertEqual(cats["rows"][1]["children"], [])    # Tas has no sub-categories: no breakdown row
        self.assertEqual(cats["rows"][2]["missing_cost"], 1)
        self.assertEqual(cats["missing_cost"], 1)
        # The categories add up to the report's own figures: gross before the order discount, and HPP.
        self.assertEqual(cats["revenue"], report["totals"]["gross"])
        self.assertEqual(cats["cogs"], report["totals"]["cogs"])
        self.assertEqual(report["totals"]["net_sales"], cats["revenue"] - Decimal(50_000))

    def test_page_and_csv(self):
        self.sell("Runner", self.sneakers, 300_000, cost=Decimal(120_000))
        self.sell("Sandal", self.sepatu, 100_000, cost=Decimal(40_000))
        self.client.force_login(self.owner)
        url = f"/books/sales/laporan/?start={self.today}&end={self.today}"
        page = self.client.get(url)
        self.assertContains(page, "Per kategori")
        self.assertContains(page, "Langsung di Sepatu")
        csv = self.client.get(url + "&format=csv&view=kategori").content.decode()
        self.assertIn("Sepatu,,2,2,400000", csv)
        self.assertIn("Sepatu,Sneakers,1,1,300000", csv)


class AdSpendTests(OverviewTests):
    """Ads booked to Iklan Shopee / Tokopedia / TikTok Shop / Lazada (6410-6440) are taken off that channel's margin;
    Iklan & promosi (6400) is shown apart as ads not tied to a channel."""

    def spend(self, code, amount):
        from apps.accounting import bank
        from apps.accounting.models import CashTransaction
        main = bank.bank_accounts(self.store)[0]
        bank.record_cash_transaction(self.store, kind=CashTransaction.RECEIVE, bank_account=main, date=self.today,
            lines=[("3100", "Modal", Decimal(amount))], description="Modal")
        bank.record_cash_transaction(self.store, kind=CashTransaction.SPEND, bank_account=main, date=self.today,
            lines=[(code, "Iklan", Decimal(amount))], description="Iklan")

    def test_margin_after_ads_per_channel(self):
        self.order("shopee", quantity=4)          # 200.000 sales, 80.000 HPP: margin 120.000
        self.spend("6410", 50000)
        self.spend("6430", 30000)                 # TikTok ads with no TikTok sale this period
        self.spend("6400", 10000)
        report = self.report()
        rows = self.by_channel(report)
        self.assertEqual((rows["shopee"]["margin"], rows["shopee"]["ads"], rows["shopee"]["after_ads"]),
            (Decimal(120000), Decimal(50000), Decimal(70000)))
        self.assertEqual((rows["tiktok_shop"]["orders"], rows["tiktok_shop"]["after_ads"]), (0, Decimal(-30000)))
        totals = report["totals"]
        self.assertEqual((totals["ads"], totals["general_ads"], totals["after_all_ads"]),
            (Decimal(80000), Decimal(10000), Decimal(30000)))
        self.assertEqual(self.by_channel(self.report(channel="shopee"))["shopee"]["ads"], Decimal(50000))
        self.assertEqual(self.report(jenis="mitra")["totals"]["ads"], Decimal(0))

    def test_cash_book_suggests_the_channel_ad_account(self):
        from apps.accounting.cash_import import suggest
        from apps.accounting.ledger import chart_of_accounts
        accounts = chart_of_accounts(self.store)
        self.assertEqual([suggest(text, "", "out", accounts) for text in ("Iklan Shopee", "TopAds", "Iklan TikTok",
            "Iklan Instagram")], ["6410", "6420", "6430", "6400"])
