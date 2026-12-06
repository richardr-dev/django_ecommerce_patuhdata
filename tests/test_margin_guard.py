"""Kalkulator harga marketplace (2026-12-06): what a seller keeps after the marketplace's cut, and the price that
keeps the target margin, so no product is sold at a loss without the seller knowing."""
from datetime import timedelta
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import Client, TestCase
from django.utils import timezone

from apps.catalog.models import Product
from apps.channels import margin_guard
from apps.channels.margin_guard import Rates
from apps.shops.models import Store
from apps.tax.models import TaxProfile

D = Decimal


class FormulaTests(TestCase):
    def test_the_worked_example(self):
        rates = Rates(admin_pct=D(10), ads_pct=D(5), fixed_fee=D(1250), pph_pct=D("0.5"), target_pct=D(20))
        self.assertEqual(margin_guard.price_for(D(60_000), rates), D(95_000))         # 61.250 / 0,645 = 94.961 → 95.000
        q = margin_guard.quote(D(95_000), D(60_000), rates)
        self.assertEqual((q["fees"], q["ads"], q["pph"], q["received"], q["profit"]),
            (D(10_750), D(4_750), D(475), D(79_025), D(19_025)))
        self.assertEqual(q["margin"], D("20.0"))
        even = margin_guard.price_for(D(60_000), rates, margin=0)
        self.assertGreaterEqual(margin_guard.quote(even, D(60_000), rates)["profit"], 0)
        self.assertLess(margin_guard.quote(even - 200, D(60_000), rates)["profit"], 0)   # the lowest such price

    def test_a_pkp_price_includes_ppn_and_the_margin_is_on_the_dpp(self):
        rates = Rates(admin_pct=D(10), pph_pct=D("0.5"), target_pct=D(20))
        price = margin_guard.price_for(D(60_000), rates, vat=D("0.11"))
        q = margin_guard.quote(price, D(60_000), rates, vat=D("0.11"))
        self.assertEqual(q["ppn"], price - q["dpp"])
        self.assertGreaterEqual(q["margin"], D(20))
        self.assertGreater(price, margin_guard.price_for(D(60_000), rates))           # PPN makes it dearer

    def test_no_price_works_when_the_cut_and_margin_reach_everything(self):
        self.assertIsNone(margin_guard.price_for(D(10_000), Rates(admin_pct=D(60), target_pct=D(40))))


class PageTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user("seller")
        self.store = Store.objects.create(owner=self.owner, name="Ruuma", slug="ruuma")
        TaxProfile.objects.create(store=self.store, is_pkp=False)
        self.client = Client()
        self.client.force_login(self.owner)
        self.cheap = Product.objects.create(store=self.store, sku="RUGI", slug="rugi", name="Kaos rugi",
            price=D(60_000), cost_price=D(58_000))
        self.fine = Product.objects.create(store=self.store, sku="AMAN", slug="aman", name="Kaos aman",
            price=D(200_000), cost_price=D(60_000))
        Product.objects.create(store=self.store, sku="NOHPP", slug="nohpp", name="Kaos tanpa HPP", price=D(50_000))

    def test_products_are_sorted_with_losses_first(self):
        check = margin_guard.check_catalog(self.store, "shopee", margin_guard.rates_for(self.store, "shopee"),
            timezone.localdate())
        self.assertEqual([row["sku"] for row in check["rows"]], ["RUGI", "NOHPP", "AMAN"])
        self.assertEqual(check["counts"], {"loss": 1, "thin": 0, "nocost": 1, "ok": 1})
        loss = check["rows"][0]
        self.assertLess(loss["quote"]["profit"], 0)
        self.assertGreater(loss["suggested"], loss["price"])

    def test_the_page_saves_the_company_table_and_shows_the_check(self):
        page = self.client.get("/books/marketplace/harga/?mp=shopee")
        self.assertContains(page, "Kalkulator harga marketplace")
        self.assertContains(page, "masih perkiraan")
        self.assertContains(page, "Kaos rugi")
        self.client.post("/books/marketplace/harga/", {"mp": "tiktok_shop", "action": "save", "admin_pct": "8",
            "service_pct": "5,5", "payment_pct": "1", "affiliate_pct": "0", "ads_pct": "3", "fixed_fee": "1.250",
            "pph_pct": "0,5", "target_pct": "25"})
        rates = margin_guard.rates_for(self.store, "tiktok_shop")
        self.assertEqual((rates.source, rates.service_pct, rates.fixed_fee, rates.target_pct),
            ("own", D("5.5"), D(1250), D(25)))
        page = self.client.get("/books/marketplace/harga/?mp=tiktok_shop")
        self.assertNotContains(page, "masih perkiraan")
        csv = self.client.get("/books/marketplace/harga/?mp=tiktok_shop&status=loss&format=csv")
        self.assertIn("RUGI", csv.content.decode())
        self.assertNotIn("AMAN", csv.content.decode())

    def test_impossible_rates_are_refused(self):
        with self.assertRaises(margin_guard.MarginError):
            margin_guard.save_rates(self.store, "shopee", {"admin_pct": "60", "target_pct": "45"})

    def test_real_rates_come_from_released_orders(self):
        from apps.channels.models import ChannelOrder, ChannelOrderIncome, SalesChannel
        from apps.orders.models import Order
        channel = SalesChannel.objects.create(store=self.store, platform="shopee", name="Shopee Ruuma")
        order = Order.objects.create(store=self.store, customer_name="Budi", phone="1", shipping_address="-",
            subtotal=D(100_000), shipping_cost=D(10_000), total=D(110_000), channel="shopee",
            idempotency_key="sp-1")
        co = ChannelOrder.objects.create(channel=channel, order=order, external_order_id="SP-1")
        ChannelOrderIncome.objects.create(channel_order=co, commission=D(8_000), service_fee=D(4_000),
            affiliate=D(2_000), ads=D(3_000), pph22=D(500), net_released=D(92_500),
            released_on=timezone.localdate() - timedelta(days=3))
        real = margin_guard.real_rates(self.store, "shopee", timezone.localdate())
        self.assertEqual((real["orders"], real["admin_pct"], real["service_pct"], real["affiliate_pct"],
            real["ads_pct"], real["pph_pct"]), (1, D("8.00"), D("4.00"), D("2.00"), D("3.00"), D("0.50")))
        self.client.post("/books/marketplace/harga/", {"mp": "shopee", "action": "use_real"})
        self.assertEqual(margin_guard.rates_for(self.store, "shopee").admin_pct, D(8))
        self.assertIsNone(margin_guard.real_rates(self.store, "lazada", timezone.localdate()))   # no orders there


class LosingSalesTests(PageTests):
    def test_beranda_names_products_sold_at_a_loss(self):
        from apps.channels import recon
        from apps.channels.models import ChannelOrder, SalesChannel
        from apps.orders.models import Order, OrderItem
        channel = SalesChannel.objects.create(store=self.store, platform="shopee", name="Shopee Ruuma")
        order = Order.objects.create(store=self.store, customer_name="Budi", phone="1", shipping_address="-",
            subtotal=D(60_000), total=D(60_000), channel="shopee", idempotency_key="sp-2")
        OrderItem.objects.create(order=order, product=self.cheap, name="Kaos rugi", sku="RUGI", unit_price=D(60_000),
            quantity=2, line_total=D(120_000))
        ChannelOrder.objects.create(channel=channel, order=order, external_order_id="SP-2")
        losing = margin_guard.losing_sales(self.store, timezone.localdate())
        self.assertEqual([(row["platform"], row["sku"]) for row in losing], [("shopee", "RUGI")])
        items = recon.todo_items(self.store, full_books=False)
        self.assertTrue(any("rugi" in item["label"] and item["count"] == 1 for item in items), items)


class PartnerTableTests(PageTests):
    """Konsol partner › Tarif marketplace: one reference table per marketplace for every company."""

    def setUp(self):
        super().setUp()
        self.partner = User.objects.create_superuser("partner", password="x")
        self.console = Client()
        self.console.force_login(self.partner)

    def _save(self, **values):
        data = {"platform": "shopee", "admin_pct": "9", "service_pct": "4,5", "payment_pct": "0", "affiliate_pct": "0",
            "ads_pct": "0", "fixed_fee": "1.250", "note": "Pengumuman Shopee Jan 2027"}
        data.update(values)
        return self.console.post("/platform/tarif-marketplace/", data)

    def test_only_the_partner_opens_it(self):
        self.assertEqual(self.client.get("/platform/tarif-marketplace/").status_code, 302)
        page = self.console.get("/platform/tarif-marketplace/")
        self.assertContains(page, "Tarif marketplace")
        self.assertContains(page, "Masih perkiraan bawaan")

    def test_a_company_without_its_own_table_follows_the_partner(self):
        self._save()
        rates = margin_guard.rates_for(self.store, "shopee")
        self.assertEqual((rates.source, rates.admin_pct, rates.service_pct, rates.fixed_fee),
            ("partner", D(9), D("4.5"), D(1250)))
        page = self.client.get("/books/marketplace/harga/?mp=shopee")
        self.assertContains(page, "Memakai tarif acuan")
        self.assertContains(page, "Pengumuman Shopee Jan 2027")
        self.assertNotContains(page, "masih perkiraan")
        self.console.post("/platform/tarif-marketplace/", {"platform": "shopee", "clear": "1"})
        self.assertEqual(margin_guard.rates_for(self.store, "shopee").source, "default")

    def test_a_company_with_an_older_table_is_told_and_can_take_it_over(self):
        margin_guard.save_rates(self.store, "shopee", {"admin_pct": "5", "pph_pct": "0,5", "target_pct": "30"})
        from apps.channels.models import MarketplaceFeeProfile
        MarketplaceFeeProfile.objects.filter(store=self.store).update(updated_at=timezone.now() - timedelta(days=1))
        self._save()
        self.assertIsNotNone(margin_guard.partner_newer(self.store, "shopee"))
        page = self.client.get("/books/marketplace/harga/?mp=shopee")
        self.assertContains(page, "Pakai tarif acuan")
        self.client.post("/books/marketplace/harga/", {"mp": "shopee", "action": "use_partner"})
        rates = margin_guard.rates_for(self.store, "shopee")
        self.assertEqual((rates.source, rates.admin_pct, rates.target_pct), ("own", D(9), D(30)))   # target kept
        self.assertIsNone(margin_guard.partner_newer(self.store, "shopee"))

    def test_impossible_partner_rates_are_refused_and_kept_on_the_page(self):
        page = self._save(admin_pct="85")
        self.assertContains(page, "80% atau lebih")
        self.assertContains(page, 'value="85"')
        self.assertIsNone(margin_guard.partner_rates("shopee"))


class CategoryFeeTests(PageTests):
    def test_a_category_fee_replaces_the_admin_fee_and_a_sub_category_inherits_it(self):
        from apps.catalog.models import Category
        shoes = Category.objects.create(store=self.store, name="Sepatu", slug="sepatu")
        sneakers = Category.objects.create(store=self.store, name="Sneakers", slug="sneakers", parent=shoes)
        Product.objects.filter(pk=self.fine.pk).update(category=sneakers)
        self.client.post("/books/marketplace/harga/", {"mp": "shopee", "action": "categories",
            f"cat_{shoes.pk}": "15", f"cat_{sneakers.pk}": ""})
        self.assertEqual(margin_guard.category_fees(self.store, "shopee"), {shoes.pk: D(15)})
        table = margin_guard.rates_for(self.store, "shopee")
        self.fine.refresh_from_db()
        self.assertEqual(margin_guard.for_product(table, self.fine, {shoes.pk: D(15)}).admin_pct, D(15))
        check = margin_guard.check_catalog(self.store, "shopee", table, timezone.localdate())
        row = next(row for row in check["rows"] if row["sku"] == "AMAN")
        self.assertEqual((row["admin_pct"], row["category_fee"]), (D(15), "Sepatu"))
        other = next(row for row in check["rows"] if row["sku"] == "RUGI")
        self.assertEqual(other["admin_pct"], table.admin_pct)
        page = self.client.get("/books/marketplace/harga/?mp=shopee")
        self.assertContains(page, "admin 15% (Sepatu)")
        self.client.post("/books/marketplace/harga/", {"mp": "shopee", "action": "categories", f"cat_{shoes.pk}": ""})
        self.assertEqual(margin_guard.category_fees(self.store, "shopee"), {})

    def test_a_wrong_category_fee_is_refused(self):
        from apps.catalog.models import Category
        shoes = Category.objects.create(store=self.store, name="Sepatu", slug="sepatu")
        with self.assertRaises(margin_guard.MarginError):
            margin_guard.save_category_fees(self.store, "shopee", {shoes.pk: "abc"})
