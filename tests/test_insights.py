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
            self.assertContains(page, reverse("merchant-analysis-restock") + "?range=90d")   # tabs keep the period
            partial = self.client.get(url + "?range=7d", HTTP_HX_REQUEST="true")
            self.assertNotContains(partial, "<html")
            csv = self.client.get(url + "?format=csv")
            self.assertEqual(csv["Content-Type"], "text/csv; charset=utf-8")
        csv = self.client.get(reverse("merchant-analysis-products") + "?format=csv&range=30d").content.decode("utf-8-sig")
        self.assertIn("A;Kabel;KBL;6", csv)
        self.assertIn("Kipas;KPS;5;200000", csv)

    def test_restock_worked_example(self):
        """Kabel sold 6 in the last 28 days = 0,21 a day. With 2 left it runs out in 9 days, before goods ordered
        today arrive (14 days): order 0,21 x (14 + 30) = 9,4 → 10, less the 2 held = 8."""
        InventoryLevel.objects.filter(product=self.kabel).update(on_hand=2)
        a = insights.restock(self.store, {}, self.today)
        kabel = next(r for r in a["rows"] if r["label"] == "Kabel")
        self.assertEqual((kabel["units"], kabel["stock"], kabel["days"], kabel["state"], kabel["order"]),
            (6, 2, 9, "segera", 8))
        self.assertEqual(kabel["runs_out"], self.today + timedelta(days=9))
        self.assertEqual(kabel["order_value"], D(480_000))      # 8 x 60.000
        lampu = next(r for r in a["rows"] if r["label"] == "Lampu")
        self.assertEqual(lampu["state"], "berlebih")             # 97 left at 2 per 28 days
        self.assertEqual(a["rows"][0]["label"], "Kabel")         # soonest to run out first
        longer = insights.restock(self.store, {"lead": "7", "cover": "14"}, self.today)
        self.assertEqual(next(r for r in longer["rows"] if r["label"] == "Kabel")["order"], 3)   # ceil(4,5) - 2
        self.assertEqual(len(a["weeks"]["weeks"]), 16)
        self.assertEqual(a["weeks"]["per_week"], D(175_000))     # 700.000 before PPN in 28 days, x 7 / 28

    def test_restock_follows_last_years_pattern(self):
        """A year ago Kabel sold 4 in the 28 days before (Rp400.000, the base) and 8 in the 28 days after (Rp800.000):
        twice the pace. With lead 14 + cover 14 the coming speed is 6/28 x 2 = 12/28 a day: order 12 - 2 held = 10
        (6 - 2 = 4 on the plain average), and the 2 held last 4 days, not 9."""
        ago = timedelta(days=364)
        self.sell(self.customer, (ago + timedelta(days=14)).days, kabel=4)       # in last year's base window
        for days_after in (3, 10, 17, 24):                                       # last year's coming 28 days
            self.sell(self.customer, (ago - timedelta(days=days_after)).days, kabel=2)
        InventoryLevel.objects.filter(product=self.kabel).update(on_hand=2)
        params = {"lead": "14", "cover": "14"}
        a = insights.restock(self.store, params, self.today)
        kabel = next(r for r in a["rows"] if r["label"] == "Kabel")
        self.assertEqual((a["factor"], kabel["order"], kabel["days"], kabel["week_ahead"]), (D(2), 10, 4, 3))
        self.assertTrue(a["weeks"]["seasonal"])
        plain = insights.restock(self.store, {**params, "musim": "0"}, self.today)
        kabel = next(r for r in plain["rows"] if r["label"] == "Kabel")
        self.assertEqual((plain["factor"], kabel["order"], kabel["days"]), (1, 4, 9))
        self.assertTrue(plain["season_possible"])
        self.assertEqual(plain["weeks"]["next4"], plain["weeks"]["per_week"] * 4)
        self.client.force_login(self.owner)
        page = self.client.get(reverse("merchant-analysis-restock") + "?lead=14&cover=14").content.decode()
        self.assertIn("Mengikuti pola tahun lalu", page)
        self.assertIn("Ikuti pola tahun lalu", page)

    def test_overview_collects_one_number_from_every_page(self):
        InventoryLevel.objects.filter(product=self.kabel).update(on_hand=0)
        a = insights.overview(self.store, {"range": "30d"}, self.today)
        self.assertEqual((a["net"], a["invoices"], a["active"], a["out"]), (D(700_000), 3, 2, 1))
        self.assertEqual(a["top_product"]["label"], "Kabel")
        self.assertEqual((a["pair"]["a"], a["pair"]["b"]), ("Kabel", "Lampu"))
        self.client.force_login(self.owner)
        page = self.client.get(reverse("merchant-analysis-overview"))
        self.assertContains(page, "Ringkasan analisis")
        self.assertContains(page, "1 habis")
        self.assertContains(page, reverse("merchant-analysis-restock") + "?status=habis")
        restock = self.client.get(reverse("merchant-analysis-restock") + "?status=habis")
        self.assertContains(restock, "sudah habis")
        csv = self.client.get(reverse("merchant-analysis-restock") + "?format=csv").content.decode("utf-8-sig")
        self.assertIn("Kabel;KBL;Habis;6", csv)

    def test_profit_per_channel_after_ads(self):
        a = insights.channel_profit(self.store, {"range": "30d"}, self.today)
        self.assertEqual(len(a["rows"]), 1)
        manual = a["rows"][0]
        self.assertEqual((manual["orders"], manual["kept"], manual["cogs"]), (3, D(700_000), D(420_000)))
        self.assertEqual(manual["after_ads"], D(280_000))          # no fees, courier or ads on a manual sale
        self.client.force_login(self.owner)
        page = self.client.get(reverse("merchant-analysis-channels") + f"?pilih={manual['code']}")
        self.assertContains(page, "dari penjualan ke laba")
        csv = self.client.get(reverse("merchant-analysis-channels") + "?format=csv").content.decode("utf-8-sig")
        self.assertIn(";3;700000", csv)

    def test_weekly_digest_settings_sending_and_the_worker(self):
        from django.core import mail
        from django.core.management import call_command

        from apps.channels import digest
        from apps.channels.models import AnalysisDigest
        self.client.force_login(self.owner)
        url = reverse("merchant-analysis-overview")
        self.client.post(url, {"action": "digest_save", "enabled": "1", "recipients": "bukan-email", "weekday": "0"})
        self.assertFalse(AnalysisDigest.objects.exists())          # refused, nothing saved
        self.client.post(url, {"action": "digest_save", "enabled": "1", "weekday": str(self.today.weekday()),
            "recipients": "Pemilik@Toko.id, keuangan@toko.id\npemilik@toko.id"})
        saved = AnalysisDigest.objects.get()
        self.assertEqual((saved.enabled, saved.emails()), (True, ["pemilik@toko.id", "keuangan@toko.id"]))
        self.client.post(url, {"action": "digest_send"})
        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        self.assertIn("Ringkasan penjualan", message.subject)
        self.assertIn("Penjualan bersih sebelum PPN: Rp", message.body)
        self.assertIn("Rp", message.alternatives[0][0])
        mail.outbox.clear()
        import io
        call_command("run_books", stdout=io.StringIO())             # sent today already: not again
        self.assertEqual(len(mail.outbox), 0)
        AnalysisDigest.objects.update(last_sent_on=None)
        self.assertEqual(digest.run_all(self.today), 1)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("wa.me", self.client.get(url).content.decode())
        viewer = self.store.owner.__class__.objects.create_user("an-viewer", password="x")
        from apps.shops.models import StoreStaff
        StoreStaff.objects.create(store=self.store, user=viewer, role="viewer")
        self.client.force_login(viewer)
        self.assertEqual(self.client.post(url, {"action": "digest_send"}).status_code, 403)

    def test_monthly_digest_with_the_analysis_pack_attached(self):
        """Monthly: sent on the 1st for the whole month before, with the Excel and PDF of that month attached."""
        import datetime as dt
        import io

        import openpyxl
        from django.core import mail

        from apps.channels import digest
        from apps.channels.models import AnalysisDigest
        self.client.force_login(self.owner)
        url = reverse("merchant-analysis-overview")
        self.client.post(url, {"action": "digest_save", "enabled": "1", "frequency": "monthly", "weekday": "0",
            "recipients": "pemilik@toko.id", "attach_pdf": "1", "attach_xlsx": "1"})
        saved = AnalysisDigest.objects.get()
        self.assertEqual((saved.frequency, saved.attach_pdf, saved.attach_xlsx), ("monthly", True, True))
        first = (self.today.replace(day=1) + dt.timedelta(days=32)).replace(day=1)       # the 1st of next month
        self.assertEqual(digest.run_all(first - dt.timedelta(days=1)), 0)              # not the 1st: nothing
        self.assertEqual(digest.run_all(first), 1)
        message = mail.outbox[-1]
        self.assertIn("bulanan", message.subject)
        names = [a[0] for a in message.attachments]
        stem = f"paket-analisis-{self.store.slug}-{self.today.replace(day=1):%Y%m%d}-{first - dt.timedelta(days=1):%Y%m%d}"
        self.assertEqual(names, [f"{stem}.xlsx", f"{stem}.pdf"])
        self.assertTrue(message.attachments[1][1].startswith(b"%PDF"))
        book = openpyxl.load_workbook(io.BytesIO(message.attachments[0][1]))
        self.assertIn("Ringkasan", book.sheetnames[0])
        self.assertEqual(digest.month_before(dt.date(2026, 3, 1)), (dt.date(2026, 2, 1), dt.date(2026, 2, 28)))
        self.assertEqual(digest.run_all(first), 0)                                     # once a day only

    def test_analysis_pack_excel_and_pdf_agree_with_the_pages(self):
        import io

        from openpyxl import load_workbook
        from pypdf import PdfReader

        from apps.shops.models import AuditLog
        self.client.force_login(self.owner)
        url = reverse("merchant-analysis-overview")
        got = self.client.get(url + "?range=30d&format=xlsx")
        self.assertEqual(got.status_code, 200)
        self.assertIn("paket-analisis-", got["Content-Disposition"])
        wb = load_workbook(io.BytesIO(got.content))
        self.assertEqual(wb.sheetnames, ["Ringkasan", "Laba per channel", "Produk ABC", "Ukuran", "Pelanggan",
            "Restock", "Jam & hari", "Dibeli bersamaan"])
        summary = {r[0]: r[1] for r in wb["Ringkasan"].iter_rows(values_only=True) if r[0]}
        self.assertEqual((summary["Penjualan bersih"], summary["Laba kotor"], summary["Jumlah invoice"]),
            (700_000, 280_000, 3))                         # the same figures as products(): Kabel 600.000 + Lampu 100.000
        products = {r[1]: r for r in wb["Produk ABC"].iter_rows(min_row=5, values_only=True) if r[0] in ("A", "B", "C")}
        self.assertEqual((products["Kabel"][0], products["Kabel"][4]), ("A", 600_000))
        self.assertIn("Kipas", [r[0] for r in wb["Produk ABC"].iter_rows(values_only=True)])     # did not sell
        pdf = self.client.get(url + "?range=30d&format=pdf")
        self.assertEqual(pdf["Content-Type"], "application/pdf")
        text = " ".join(p.extract_text() for p in PdfReader(io.BytesIO(pdf.content)).pages)
        self.assertIn("PAKET ANALISIS PENJUALAN", text)
        self.assertIn("Rp700.000", text)
        self.assertIn("Kabel", text)
        self.assertEqual(AuditLog.objects.filter(store=self.store, action="analysis.pack_exported").count(), 2)

    def test_one_page_five_subjects_and_sales_analytics_takes_the_analysis_periods(self):
        self.client.force_login(self.owner)
        page = self.client.get(reverse("merchant-sales-analytics") + "?range=90d").content.decode()
        self.assertIn("Omzet · 90 hari terakhir", page)        # 90 hari is not an invoice-list preset
        self.assertIn("Tren &amp; channel", page)               # the Penjualan subject's analyses
        self.assertIn(reverse("merchant-analysis-channels") + "?range=90d", page)
        self.assertNotIn("Filter aktif", page)                  # the period is already a chip in the filter card
        o = insights.overview(self.store, {"range": "30d"}, self.today)
        self.assertEqual((o["best_channel"]["label"], o["losing_channels"]), ("Manual / Chat", 0))
        overview = self.client.get(reverse("merchant-analysis-overview")).content.decode()
        for subject in ("Ringkasan", "Penjualan", "Produk", "Pelanggan", "Stok", "channel terbaik", "asal pembeli"):
            self.assertIn(subject, overview)
