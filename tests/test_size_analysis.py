"""Analisis ukuran & varian. Sepatu has sizes 40, 41, 42 (Hitam) and 41 (Putih); a Kaos has no variants. Sold:
41 Hitam ×5 + 41 Putih ×2 today, 42 ×3 today, 40 ×1 ten days ago; a void invoice of 9 × 40 does not count; one 41
comes back on a credit note. So 41 leads with 7 units (2 colours added), 42 has 3, 40 has 1, and the Kaos has no
size."""
import datetime
from decimal import Decimal

from django.urls import reverse
from test_sales_docs import Base

from apps.catalog.models import Product, ProductVariant
from apps.channels import size_analysis
from apps.orders.stock import receive_goods, record_opening_balances
from apps.tax.credit_notes import create_credit_note
from apps.tax.posting import void_invoice
from apps.tax.sales import create_sales_invoice

D = Decimal


class SizeAnalysisTests(Base):
    def setUp(self):
        super().setUp()
        record_opening_balances(self.store)
        self.sepatu = Product.objects.create(store=self.store, sku="SPT", name="Sepatu", slug="sepatu", price=300_000)
        self.v = {}
        for colour, size in (("Hitam", "40"), ("Hitam", "41"), ("Hitam", "42"), ("Putih", "41")):
            variant = ProductVariant.objects.create(product=self.sepatu, name=f"{colour} / {size}",
                sku=f"SPT-{colour[0]}-{size}", cost_price=D(150_000),
                attributes={"Varian": colour, "Ukuran": size})
            receive_goods(store=self.store, product=self.sepatu, variant=variant, quantity=20,
                unit_cost=variant.cost_price)
            self.v[(colour, size)] = variant
        self.kaos = Product.objects.create(store=self.store, sku="KAOS", name="Kaos", slug="kaos", price=80_000)
        receive_goods(store=self.store, product=self.kaos, quantity=10, unit_cost=D(40_000))
        self.sell([(("Hitam", "41"), 5), (("Putih", "41"), 2)])
        self.sell([(("Hitam", "42"), 3)], kaos=1)
        self.sell([(("Hitam", "40"), 1)], issued_on=self.today - datetime.timedelta(days=10))
        void_invoice(self.sell([(("Hitam", "40"), 9)]))
        returned = self.sell([(("Hitam", "41"), 1)], issued_on=self.today - datetime.timedelta(days=40))
        item = returned.items.get()
        create_credit_note(returned, lines=[{"item": item, "description": item.description, "quantity": 1,
            "unit_price": item.unit_price, "restock": True}], issued_on=self.today)

    def sell(self, lines, kaos=0, **extra):
        rows = [{"variant": self.v[key], "qty": qty, "unit_price": D(300_000)} for key, qty in lines]
        if kaos:
            rows.append({"product": self.kaos, "qty": kaos, "unit_price": D(80_000)})
        return create_sales_invoice(self.store, lines=rows, buyer_name="Budi", customer=self.customer,
            on_credit=True, **extra)

    def analyze(self, **params):
        return size_analysis.analyze(self.store, {"range": "30d", **params}, self.today)

    def test_the_best_selling_size_adds_every_colour_and_leaves_void_invoices_out(self):
        a = self.analyze()
        units = {r["key"]: r["units"] for r in a["rows"]}
        self.assertEqual(units, {"41": 7, "42": 3, "40": 1, size_analysis.NO_SIZE: 1})
        self.assertEqual(a["top"]["key"], "41")
        self.assertEqual(a["units"], 12)
        self.assertEqual(a["revenue"], D(3_380_000))          # 11 × 300.000 + 80.000
        top = a["rows"][0]
        self.assertEqual((top["key"], top["avg_price"], round(top["share"], 1)), ("41", D(300_000), 58.3))
        self.assertEqual(top["stock"], 33)                     # 15 Hitam + 18 Putih left (one came back)
        self.assertEqual(top["returned"], 1)                   # the credit note is dated today

    def test_size_order_and_other_views(self):
        a = self.analyze(urut="ukuran")
        self.assertEqual([r["key"] for r in a["rows"]], ["40", "41", "42", size_analysis.NO_SIZE])
        colours = {r["key"]: r["units"] for r in self.analyze(dim="warna")["rows"]}
        self.assertEqual(colours, {"Hitam": 9, "Putih": 2, size_analysis.NO_COLOUR: 1})
        products = {r["key"]: r["units"] for r in self.analyze(dim="produk")["rows"]}
        self.assertEqual(products, {"Sepatu": 11, "Kaos": 1})
        self.assertEqual(sorted(size_analysis.LETTER_SIZES[:5], key=size_analysis.size_order),
            ["XXS", "XS", "S", "M", "L"])
        self.assertEqual(sorted(["XL", "42", "M", "9", "Tanpa ukuran"], key=size_analysis.size_order),
            ["9", "42", "M", "XL", "Tanpa ukuran"])

    def test_the_trend_toggles_daily_weekly_monthly_and_focuses_one_size(self):
        daily = self.analyze(grain="day")
        self.assertEqual(len(daily["series"]), 30)
        self.assertEqual(sum(s["units"] for s in daily["series"]), 12)
        self.assertEqual(daily["series"][-1]["units"], 11)       # today
        weekly = self.analyze(grain="week")
        self.assertEqual(sum(s["units"] for s in weekly["series"]), 12)
        self.assertTrue(all(s["start"].weekday() == 0 for s in weekly["series"]))
        monthly = self.analyze(range="12m", grain="month")
        self.assertEqual(len(monthly["series"]), 12)
        self.assertEqual(sum(s["units"] for s in monthly["series"]), 13)   # with the sale 40 days ago
        self.assertEqual(self.analyze(range="12m", grain="day")["grain"], "week")   # 365 daily columns: weekly
        focused = self.analyze(pilih="42")
        self.assertEqual((focused["selected"], sum(s["units"] for s in focused["series"])), ("42", 3))
        pivot = {row["key"]: row["total"] for row in focused["pivot"]}
        self.assertEqual(pivot["41"], 7)
        omzet = self.analyze(ukur="omzet")
        self.assertEqual(sum(s["value"] for s in omzet["series"]), D(3_380_000))

    def test_the_page_menu_and_csv(self):
        self.client.force_login(self.owner)
        page = self.client.get(reverse("merchant-size-analysis"))
        self.assertContains(page, "Ukuran &amp; varian terlaris")
        self.assertContains(page, 'data-pick="41"')
        self.assertContains(page, "Harian")
        partial = self.client.get(reverse("merchant-size-analysis") + "?dim=warna&grain=week", HTTP_HX_REQUEST="true")
        self.assertContains(partial, 'data-pick="Hitam"')
        self.assertNotContains(partial, "<html")
        csv = self.client.get(reverse("merchant-size-analysis") + "?format=csv").content.decode("utf-8-sig")
        self.assertIn("Ukuran;Unit terjual", csv)
        self.assertIn("41;7", csv)
        dashboard = self.client.get(reverse("merchant-dashboard"))
        self.assertContains(dashboard, reverse("merchant-size-analysis"))
