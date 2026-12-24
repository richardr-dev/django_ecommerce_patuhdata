"""Rekonsiliasi per pesanan (2026-12-12, user: "continue the development for … reconciliation").

Worked example: a Shopee shop with the Kalkulator harga table at 10% admin and PPh 22 0,5% sells four orders of
2 x 50.000 = 100.000 (no ongkir). Each should release 100.000 − 10.000 − 500 = 89.500; the tolerance is
max(Rp1.000, 3% of 100.000) = Rp3.000.
- S1 released 89.000 (gap −500): cocok;
- S2 released 80.000 (gap −9.500): potongan lebih besar, Rp9.500 to claim;
- S3 sold 20 days ago, nothing released: belum cair, lewat 14 hari;
- S4 released 50.000, then cancelled: cair untuk pesanan batal.
"""
from datetime import timedelta
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone

from apps.accounting.ledger import post_pending_entries
from apps.catalog.models import Category, InventoryLevel, Product, Warehouse
from apps.channels import margin_guard, order_recon
from apps.channels.adapters import MarketplaceOrder, OrderLine
from apps.channels.income import import_income
from apps.channels.models import MarketplaceFeeProfile, SalesChannel
from apps.channels.parsers.income import IncomeRow
from apps.channels.services import import_order
from apps.orders.models import Order
from apps.shops.models import Store
from apps.tax.services import issue_pending_invoices

D = Decimal


class OrderReconTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user("or-owner")
        self.store = Store.objects.create(owner=self.owner, name="Toko", slug="toko-or")
        gudang = Warehouse.objects.create(store=self.store, name="G", code="G1")
        kopi = Product.objects.create(store=self.store, name="Kopi", slug="kopi", sku="KOPI", price=50000,
            cost_price=30000)
        InventoryLevel.objects.create(warehouse=gudang, product=kopi, on_hand=50)
        self.channel = SalesChannel.objects.create(store=self.store, platform="shopee", name="Kopi Official")
        margin_guard.save_rates(self.store, "shopee", {"admin_pct": "10", "pph_pct": "0,5"})
        for order_id in ("S1", "S2", "S3", "S4"):
            import_order(self.channel, MarketplaceOrder(external_id=order_id, buyer_name="B", phone="0812",
                address="x", lines=[OrderLine(sku="KOPI", quantity=2, unit_price=D(50000))]))
        post_pending_entries()
        issue_pending_invoices()
        self.today = timezone.localdate()
        Order.objects.filter(channel_order__external_order_id="S3").update(
            created_at=timezone.now() - timedelta(days=20))
        import_income(self.channel, [
            IncomeRow(order_id="S1", net=D(89000), released_on=self.today, fees={"pph22": D(500)}, line=1),
            IncomeRow(order_id="S2", net=D(80000), released_on=self.today, fees={"pph22": D(500)}, line=2),
            IncomeRow(order_id="S4", net=D(50000), released_on=self.today, fees={}, line=3)])
        Order.objects.filter(channel_order__external_order_id="S4").update(status="cancelled")
        self.client.force_login(self.owner)

    def build(self, **kw):
        return order_recon.build(self.channel, self.today - timedelta(days=30), self.today, **kw)

    def test_the_worked_example(self):
        data = self.build()
        rows = {r.number: r for r in data["rows"]}
        self.assertEqual({n: r.status for n, r in rows.items()},
            {"S1": "cocok", "S2": "kurang", "S3": "telat", "S4": "batal"})
        self.assertEqual((rows["S1"].expected, rows["S1"].gap), (D(89500), D(-500)))
        self.assertEqual(rows["S2"].gap, D(-9500))
        self.assertEqual(rows["S3"].days, 20)
        self.assertEqual(rows["S3"].label, "Belum cair, 20 hari")
        self.assertEqual([r.number for r in data["rows"]], ["S4", "S2", "S3", "S1"])     # worst first
        totals = data["totals"]
        self.assertEqual((totals["short"], totals["on_cancelled"], totals["late"], totals["unreleased"]),
            (D(9500), D(50000), D(100000), D(100000)))
        self.assertEqual([r.number for r in order_recon.search(data["rows"], status="masalah")], ["S4", "S2", "S3"])
        self.assertEqual([r.number for r in order_recon.search(data["rows"], q="s2")], ["S2"])

    def test_by_release_date_only_released_orders_count(self):
        numbers = {r.number for r in self.build(basis="cair")["rows"]}
        self.assertEqual(numbers, {"S1", "S2", "S4"})

    def test_without_a_fee_table_nothing_is_called_right_or_wrong(self):
        """The built-in guess is not a rate: S1 and S2 "belum bisa dicek"; late and cancelled need no rate."""
        MarketplaceFeeProfile.objects.all().delete()
        data = self.build()
        self.assertEqual({r.number: r.status for r in data["rows"]},
            {"S1": "tarif", "S2": "tarif", "S3": "telat", "S4": "batal"})
        self.assertEqual({r.gap for r in data["rows"] if r.status == "tarif"}, {None})
        self.assertEqual(data["totals"]["short"], 0)
        url = f"/books/marketplace/rekonsiliasi/{self.channel.pk}/pesanan/?month={self.today:%Y-%m}"
        page = self.client.get(url)
        self.assertContains(page, "Belum bisa dicek")
        self.assertNotContains(page, ">Cocok<")
        self.assertEqual(self.client.get(url + "&format=csv&status=tarif").status_code, 200)

    def test_an_items_category_fee_is_used(self):
        """Admin 10% in the table, 19% for the category Kopi: S2 (kept 20.000) is now as expected, S1 released more."""
        kopi = Product.objects.get(sku="KOPI")
        kopi.category = Category.objects.create(store=self.store, name="Kopi", slug="kopi")
        kopi.save()
        margin_guard.save_category_fees(self.store, "shopee", {kopi.category_id: "19"})
        rows = {r.number: r for r in self.build()["rows"]}
        self.assertEqual((rows["S2"].expected, rows["S2"].status, rows["S1"].status), (D(80500), "cocok", "lebih"))

    def test_the_page_and_the_csv(self):
        url = f"/books/marketplace/rekonsiliasi/{self.channel.pk}/pesanan/?month={self.today:%Y-%m}"
        page = self.client.get(url)
        self.assertContains(page, "Rekonsiliasi per pesanan")
        self.assertContains(page, "Potongan lebih besar")
        self.assertContains(page, "Perlu dicek (")
        csv = self.client.get(url + "&status=kurang&format=csv").content.decode("utf-8-sig").splitlines()
        self.assertEqual(csv[0].split(";")[:3], ["No. pesanan", "Tanggal pesanan", "Status"])
        self.assertEqual(len(csv), 2)
        self.assertIn(";89500;80000;-9500;", csv[1])
        recon_page = self.client.get(f"/books/marketplace/rekonsiliasi/?month={self.today:%Y-%m}")
        self.assertContains(recon_page, "Cocokkan per pesanan")

    def test_another_company_cannot_open_it(self):
        other = User.objects.create_user("other")
        Store.objects.create(owner=other, name="Lain", slug="lain")
        self.client.force_login(other)
        response = self.client.get(f"/books/marketplace/rekonsiliasi/{self.channel.pk}/pesanan/")
        self.assertEqual(response.status_code, 404)
