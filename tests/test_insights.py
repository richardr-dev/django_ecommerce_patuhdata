"""The Analisis pages, worked example. Kabel (cost 60.000, sells 100.000) and Lampu (cost 30.000, sells 50.000);
Kipas holds 5 at 40.000 and never sells. Invoices:

* Ani today: Kabel 2 + Lampu 1; Ani 5 days ago: Kabel 1 + Lampu 1
* Budi today: Kabel 3
* Citra 40 days ago: Kabel 1 + Lampu 1; Dedi 200 days ago: Kabel 1

Last 30 days: Kabel 6 units, Rp600.000, laba 240.000 (class A: it alone is 86% of the sales); Lampu 2 units,
Rp100.000, laba 40.000 (class B). Kipas: Rp200.000 of stock that did not sell. Kabel + Lampu were together on 3 of
the 4 invoices of 90 days (lift 1,0). RFM: Ani juara, Budi baru, Citra perlu perhatian, Dedi tertidur."""
from datetime import timedelta
from decimal import Decimal

from django.urls import reverse
from test_sales_docs import Base

from apps.catalog.models import InventoryLevel, Product, Warehouse
from apps.channels import insights
from apps.shops.models import Customer
from apps.tax.sales import create_sales_invoice

D = Decimal


class InsightTests(Base):
    def setUp(self):
        super().setUp()
        self.kipas = Product.objects.create(store=self.store, sku="KPS", name="Kipas", slug="kipas", price=90_000,
            cost_price=40_000)
        InventoryLevel.objects.create(warehouse=Warehouse.objects.get(store=self.store), product=self.kipas, on_hand=5)
        ani = Customer.objects.create(store=self.store, name="Ani", phone="0811")
        citra = Customer.objects.create(store=self.store, name="Citra")
        dedi = Customer.objects.create(store=self.store, name="Dedi")
        self.sell(ani, 0, kabel=2, lampu=1)
        self.sell(ani, 5, kabel=1, lampu=1)
        self.sell(self.customer, 0, kabel=3)
        self.sell(citra, 40, kabel=1, lampu=1)
        self.sell(dedi, 200, kabel=1)

    def sell(self, customer, days_ago, kabel=0, lampu=0):
        lines = [{"product": self.kabel, "qty": kabel, "unit_price": D(100_000)}]
        if lampu:
            lines.append({"product": self.lampu, "qty": lampu, "unit_price": D(50_000)})
        return create_sales_invoice(self.store, lines=lines, buyer_name=customer.name, customer=customer,
            issued_on=self.today - timedelta(days=days_ago), on_credit=True)

    def test_products_abc_margin_and_stock_that_did_not_sell(self):
        a = insights.products(self.store, {"range": "30d"}, self.today)
        rows = {r["label"]: r for r in a["rows"]}
        kabel, lampu = rows["Kabel"], rows["Lampu"]
        self.assertEqual((kabel["units"], kabel["net"], kabel["profit"], kabel["grade"]), (6, D(600_000), D(240_000), "A"))
        self.assertEqual((lampu["units"], lampu["net"], lampu["profit"], lampu["grade"]), (2, D(100_000), D(40_000), "B"))
        self.assertEqual((a["net"], a["profit"], round(a["margin"], 1)), (D(700_000), D(280_000), 40.0))
        self.assertEqual(round(kabel["change"]), 500)          # 100.000 in the 30 days before (Citra)
        self.assertEqual((kabel["stock"], kabel["cover_days"], kabel["slow"]), (92, 460, True))
        self.assertEqual([(d["label"], d["units"], d["value"]) for d in a["dead"]], [("Kipas", 5, D(200_000))])
        only_b = insights.products(self.store, {"range": "30d", "kelas": "B"}, self.today)
        self.assertEqual([r["label"] for r in only_b["rows"]], ["Lampu"])

    def test_customers_rfm_segments_and_retention(self):
        a = insights.customers(self.store, {"range": "30d"}, self.today)
        self.assertEqual((a["buyers"], a["active"], a["repeat_pct"]), (4, 2, 50.0))
        segment = {b["name"]: b["segment"] for s in a["segments"] for b in s["buyers"]}
        self.assertEqual(segment, {"Ani": "juara", "Budi": "baru", "Citra": "perhatian", "Dedi": "tidur"})
        chosen = insights.customers(self.store, {"range": "30d", "segmen": "juara"}, self.today)
        self.assertEqual([b["name"] for b in chosen["listed"]], ["Ani"])
        self.assertEqual(len(a["cohorts"]["rows"]), 12)

    def test_busy_days_and_hours_count_only_invoices_recorded_on_their_day(self):
        a = insights.timing(self.store, {"range": "30d"}, self.today)
        self.assertEqual((a["timed"], a["untimed"]), (2, 1))   # the one dated 5 days ago was typed today
        self.assertEqual(sum(d["count"] for d in a["days"]), 3)
        self.assertEqual(a["best_day"]["day"], insights.WEEKDAYS[self.today.weekday()])

    def test_bought_together(self):
        a = insights.baskets(self.store, {}, self.today)           # 90 days by default
        self.assertEqual((a["invoices"], a["multi"]), (4, 3))
        pair = a["rows"][0]
        self.assertEqual((pair["a"], pair["b"], pair["together"], pair["lift"]), ("Kabel", "Lampu", 3, 1.0))
        self.assertEqual((round(pair["a_then_b"]), round(pair["b_then_a"])), (75, 100))

    def test_every_page_answers_with_tabs_partial_and_csv(self):
        self.client.force_login(self.owner)
        for name, text in (("merchant-analysis-products", "Kelas ABC"), ("merchant-analysis-customers", "Segmen RFM"),
                ("merchant-analysis-timing", "Hari × jam"), ("merchant-analysis-baskets", "Pasangan produk")):
            url = reverse(name)
            page = self.client.get(url + "?range=90d")
            self.assertContains(page, text)
            self.assertContains(page, reverse("merchant-size-analysis") + "?range=90d")   # tabs keep the period
            partial = self.client.get(url + "?range=7d", HTTP_HX_REQUEST="true")
            self.assertNotContains(partial, "<html")
            csv = self.client.get(url + "?format=csv")
            self.assertEqual(csv["Content-Type"], "text/csv; charset=utf-8")
        csv = self.client.get(reverse("merchant-analysis-products") + "?format=csv&range=30d").content.decode("utf-8-sig")
        self.assertIn("A;Kabel;KBL;6", csv)
        self.assertIn("Kipas;KPS;5;200000", csv)
