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


class VariantDashboardTests(SizeAnalysisTests):
    """Dasbor analisis on the same sales: the best variant is Hitam / 41 (5 units), the matrix adds colours by size,
    and every filter (warna, ukuran, produk, channel) narrows the whole dashboard."""

    def build(self, **params):
        from apps.channels import insights
        return insights.variant_dashboard(self.store, {"range": "30d", **params}, self.today)

    def test_best_variant_matrix_and_breakdowns(self):
        d = self.build()
        self.assertEqual((d["units"], d["revenue"], d["variants"]), (12, D(3_380_000), 5))
        first = d["rows"][0]
        self.assertEqual((first["product"], first["colour"], first["size"], first["units"], first["sku"]),
            ("Sepatu", "Hitam", "41", 5, "SPT-H-41"))
        self.assertEqual(first["returned"], 1)                 # the credit note dated today
        self.assertEqual(d["returned"], 1)
        hitam = next(g for g in d["grid"] if g["colour"] == "Hitam")
        self.assertEqual({c["size"]: c["value"] for c in hitam["cells"] if c["value"]}, {"40": 1, "41": 5, "42": 3})
        self.assertEqual((d["best_cell"]["colour"], d["best_cell"]["size"]), ("Hitam", "41"))
        sizes = {r["key"]: r["value"] for r in d["breakdowns"]["size"]["rows"]}
        self.assertEqual((sizes["41"], sizes["42"], sizes["40"]), (7, 3, 1))
        self.assertEqual(sum(t["value"] for t in d["trend"]), 12)
        omzet = self.build(ukur="omzet")
        self.assertEqual(omzet["rows"][0]["revenue"], D(1_500_000))

    def test_filters_narrow_the_whole_dashboard(self):
        one = self.build(warna="Hitam", ukuran="41")
        self.assertEqual((one["units"], one["variants"], [r["sku"] for r in one["rows"]]), (5, 1, ["SPT-H-41"]))
        size = self.build(ukuran="41")
        self.assertEqual(sorted(r["sku"] for r in size["rows"]), ["SPT-H-41", "SPT-P-41"])
        kaos = self.build(produk=str(self.kaos.pk))
        self.assertEqual((kaos["units"], kaos["product_name"], kaos["rows"][0]["is_variant"]), (1, "Kaos", False))
        self.assertEqual(self.build(channel="shopee")["units"], 0)

    def test_page_partial_csv_and_sidebar(self):
        self.client.force_login(self.owner)
        url = reverse("merchant-analysis-dashboard")
        page = self.client.get(url + "?range=30d").content.decode()
        for text in ("Analisis penjualan", "Matriks warna", "Varian terlaris", "SPT-H-41", 'data-detail="varian"'):
            self.assertIn(text, page)
        partial = self.client.get(url + "?range=30d&ukuran=42", HTTP_HX_REQUEST="true").content.decode()
        self.assertNotIn("<html", partial)
        self.assertIn("SPT-H-42", partial)
        self.assertNotIn("SPT-H-41", partial)
        csv = self.client.get(url + "?range=30d&format=csv").content.decode()
        self.assertIn("SPT-H-41", csv)
        beranda = self.client.get(reverse("merchant-dashboard")).content.decode()
        self.assertIn(url, beranda)                            # the sidebar's Analisis entry opens the dashboard

    def test_every_filter_sits_on_the_dashboard(self):
        """Search, buyer, warehouse, mitra and stock status narrow every block; Warna / Ukuran list only what sold
        under the other filters and come back out of band with each refresh."""
        d = self.build(q="SPT-P")
        self.assertEqual(([r["sku"] for r in d["rows"]], d["colour_choices"], d["size_choices"]), (["SPT-P-41"], ["Putih"], ["41"]))
        self.assertEqual(self.build(pelanggan="budi")["units"], 12)
        self.assertEqual(self.build(pelanggan="tidak ada")["units"], 0)
        self.assertEqual(self.build(jenis="mitra")["units"], 0)
        self.assertEqual(self.build(jenis="non")["units"], 12)
        all_states = {r["sku"]: r["state"] for r in self.build()["all_rows"]}
        self.assertEqual(all_states["SPT-H-41"], "aman")
        self.assertEqual(self.build(stok="habis")["rows"], [])
        safe = self.build(stok="aman", warna="Hitam")
        self.assertEqual((safe["units"], safe["active"], safe["listed"]), (9, 2, 3))   # tiles keep every variant
        self.client.force_login(self.owner)
        url = reverse("merchant-analysis-dashboard")
        partial = self.client.get(url + "?range=30d&q=SPT-P", HTTP_HX_REQUEST="true").content.decode()
        self.assertIn('id="dash-warna" hx-swap-oob="true"', partial)
        self.assertIn("1 saringan aktif", partial)
        page = self.client.get(url + "?range=30d").content.decode()
        for name in ('name="q"', 'name="pelanggan"', 'name="warna"', 'name="ukuran"', 'name="stok"'):
            self.assertIn(name, page)
        self.assertNotIn("hx-swap-oob", page)

    def test_gross_profit_per_variant_province_and_products_that_sold(self):
        """Sepatu costs 150.000 and sells at 300.000, the Kaos 40.000 at 80.000: Hitam / 41 earns 5 x 150.000; the
        period earns 11 x 150.000 + 40.000 = 1.690.000 on 3.380.000 (50%)."""
        d = self.build()
        first = d["rows"][0]
        self.assertEqual((first["cost"], first["profit"], first["margin"]), (D(750_000), D(750_000), 50.0))
        self.assertEqual((d["cost"], d["profit"], d["margin"], d["no_cost"]), (D(1_690_000), D(1_690_000), 50.0, 0))
        laba = self.build(ukur="laba")
        self.assertEqual((laba["value"], laba["measure_label"], laba["rows"][0]["sku"]),
            (D(1_690_000), "Laba kotor", "SPT-H-41"))
        self.assertEqual(laba["losing"], [])
        self.assertEqual(d["product_choices"], [(self.kaos.pk, "Kaos"), (self.sepatu.pk, "Sepatu")])
        self.assertEqual(d["province_choices"], ["Tanpa provinsi"])
        self.assertEqual(self.build(provinsi="Jawa Barat")["units"], 0)
        self.assertEqual(self.build(provinsi="Tanpa provinsi")["units"], 12)
        cheap = self.sell([(("Hitam", "42"), 1)])                       # sold at 300.000 but its cost was 400.000
        cheap.order.items.update(unit_cost=D(400_000))
        loss = self.build(warna="Hitam", ukuran="42")
        self.assertEqual((loss["profit"], [r["sku"] for r in loss["losing"]]), (D(350_000), []))  # 3 x 150k − 100k
        cheap.order.items.update(unit_cost=None)
        self.assertEqual(self.build(warna="Hitam", ukuran="42")["no_cost"], 1)
        self.client.force_login(self.owner)
        page = self.client.get(reverse("merchant-analysis-dashboard") + "?range=30d&ukur=laba").content.decode()
        for text in ("Laba kotor", "Untung atau rugi per varian", "Provinsi pembeli", 'name="provinsi"'):
            self.assertIn(text, page)
        csv = self.client.get(reverse("merchant-analysis-dashboard") + "?range=30d&format=csv").content.decode()
        self.assertIn("Laba kotor", csv)

    def test_most_sales_by_buyer_and_category_with_plain_findings(self):
        """The one Analisis page: sections Ringkasan, Penjualan, Produk, Pelanggan, Stok; it ranks products, variants, sizes, colours, buyers, channels,
        categories and provinces; the three sales of the period went to one customer, so 1 buyer who came back;
        the findings name the best product and variant in words; Per and Stok join the form from the results."""
        d = self.build()
        buyer = d["breakdowns"]["buyer"]["rows"][0]
        self.assertEqual((buyer["label"], buyer["units"], buyer["invoices"], buyer["filter"]),
            (self.customer.name, 12, 3, self.customer.name))
        self.assertEqual((d["buyers"], d["repeat"], d["invoices"], d["basket"]), (1, 1, 3, D(1_126_667)))
        self.assertEqual([r["label"] for r in d["breakdowns"]["category"]["rows"]], ["Tanpa kategori"])
        self.assertEqual([r["key"] for r in d["breakdowns"]["size"]["rows"]][:2], ["41", "42"])   # most sold first
        self.assertEqual([r["sku"] for r in d["top_variants"]][:1], ["SPT-H-41"])
        texts = " ".join(text for _kind, text in d["findings"])
        self.assertIn("Produk paling laku: Sepatu, 11 unit", texts)
        self.assertIn("Varian paling laku: Hitam / 41 (Sepatu)", texts)
        self.assertEqual(self.build(pelanggan=self.customer.name)["units"], 12)
        self.client.force_login(self.owner)
        page = self.client.get(reverse("merchant-analysis-dashboard") + "?range=30d").content.decode()
        for text in ('id="ringkasan"', 'id="penjualan"', 'id="produk"', 'id="pelanggan"', 'id="stok"',
                "Pelanggan terbesar", "Kategori terlaris", "Laba per channel", "Kelompok pelanggan", "Perlu dipesan",
                "Perkiraan 4 minggu", 'name="grain" form="an-form"', 'name="stok" form="an-form"',
                'data-detail="pelanggan"', 'data-detail="list"', 'name="range" id="dash-range"', "Ringkasan & email"):
            self.assertIn(text, page)
        self.assertNotIn('class="sa-tabs"', page)                  # one page: no tab strip on the Dasbor
        detail = self.client.get(reverse("merchant-analysis-customers")).content.decode()
        self.assertIn("Kembali ke Analisis penjualan", detail)
        long_name = "Sepatu Lari Ringan dengan Sol Empuk untuk Jalan Jauh Setiap Hari"
        self.sepatu.name = long_name
        self.sepatu.save(update_fields=["name"])
        page = self.client.get(reverse("merchant-analysis-dashboard") + "?range=30d").content.decode()
        self.assertIn(long_name, page)                              # product names are never cut

    def test_a_click_opens_the_item_who_bought_it_where_and_how(self):
        """The side panel: a size opens its buyers, products, variants, channels and provinces under the page's
        filters; "Lihat semua" lists every province; a buyer's panel says when they last bought and links their
        invoices; the button filters the whole page."""
        self.client.force_login(self.owner)
        url = reverse("merchant-analysis-dashboard") + "?range=30d"
        size = self.client.get(url + "&detail=ukuran&dv=42", HTTP_HX_REQUEST="true").content.decode()
        self.assertNotIn("<html", size)
        for text in ("Ukuran", "Pelanggan", self.customer.name, "Produk", "Sepatu", "Channel", "Provinsi",
                'data-set="ukuran" data-value="42"', "Saring seluruh halaman dengan ini"):
            self.assertIn(text, size)
        self.assertIn("Warna di ukuran 42", size)                  # a size opens the colours it sold in
        colour = self.client.get(url + "&detail=warna&dv=Hitam").content.decode()
        self.assertIn("Ukuran untuk warna Hitam", colour)          # a colour opens its sizes, in size order
        self.assertLess(colour.index("<b>40</b>"), colour.index("<b>41</b>"))
        product = self.client.get(url + "&detail=produk&dv=" + str(self.sepatu.pk)).content.decode()
        self.assertIn("Warna × ukuran", product)
        variant = self.client.get(url + f"&detail=varian&dv={self.v[('Hitam', '41')].pk}").content.decode()
        self.assertIn("Hitam / 41 · Sepatu", variant)              # one variant, opened by its own id
        self.assertNotIn("Warna × ukuran", variant)
        listing = self.client.get(url + "&detail=list&dv=province").content.decode()
        self.assertIn("Semua provinsi", listing)
        self.assertIn('data-detail="provinsi" data-value="Tanpa provinsi"', listing)
        everyone = self.client.get(url + "&detail=list&dv=variant").content.decode()
        self.assertIn(f'data-detail="varian" data-value="{self.v[("Hitam", "41")].pk}"', everyone)
        buyer = self.client.get(url + "&detail=pelanggan&dv=" + self.customer.name).content.decode()
        self.assertIn("Terakhir membeli", buyer)
        self.assertIn(reverse("merchant-sales-invoices") + "?q=", buyer)
        self.assertEqual(self.client.get(url + "&detail=stok&dv=x").status_code, 404)

    def test_queries_do_not_grow_with_sales_and_a_new_company_gets_a_start_guide(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        from apps.tax.models import Invoice
        with CaptureQueriesContext(connection) as before:
            self.build(ukur="laba")
        for _ in range(4):
            self.sell([(("Hitam", "40"), 1), (("Putih", "41"), 1)], kaos=1)
        with CaptureQueriesContext(connection) as after:
            self.build(ukur="laba")
        self.assertEqual(len(after), len(before))
        self.assertFalse(self.build()["first_sale"])
        Invoice.objects.filter(store=self.store).update(status=Invoice.STATUS_VOID)
        empty = self.build()
        self.assertTrue(empty["first_sale"])
        self.client.force_login(self.owner)
        page = self.client.get(reverse("merchant-analysis-dashboard")).content.decode()
        self.assertIn("Dasbor ini terisi sendiri", page)
        self.assertIn(reverse("merchant-invoice-batch"), page)
        self.assertNotIn('class="tiles"', page)


class RetailVariantTests(Base):
    """A coffee shop: Kopi Gayo is sold in 250 g, 500 g and 1 kg, ground (Bubuk) or whole beans (Biji), no colours.
    Sold: 250 g Bubuk x4, 1 kg Bubuk x1, 500 g Biji x2 today. The dashboard has no colour card, a "Gilingan" card
    of its own, a Gilingan x Ukuran grid, sizes by weight (250 g < 500 g < 1 kg) and variants named "Bubuk / 250 g"."""

    def setUp(self):
        super().setUp()
        record_opening_balances(self.store)
        self.kopi = Product.objects.create(store=self.store, sku="GAYO", name="Kopi Gayo", slug="gayo", price=90_000)
        self.v = {}
        for size, grind in (("250 g", "Bubuk"), ("500 g", "Biji"), ("1 kg", "Bubuk")):
            self.v[(size, grind)] = variant = ProductVariant.objects.create(product=self.kopi,
                name=f"{grind} / {size}", sku=f"GAYO-{grind[:2]}-{size.replace(' ', '')}", cost_price=D(50_000),
                attributes={"Ukuran": size, "Gilingan": grind})
            receive_goods(store=self.store, product=self.kopi, variant=variant, quantity=20, unit_cost=D(50_000))
        rows = [{"variant": self.v[k], "qty": q, "unit_price": D(90_000)}
            for k, q in ((("250 g", "Bubuk"), 4), (("1 kg", "Bubuk"), 1), (("500 g", "Biji"), 2))]
        create_sales_invoice(self.store, lines=rows, buyer_name="Sari", customer=self.customer, on_credit=True)

    def build(self, **params):
        from apps.channels import insights
        return insights.variant_dashboard(self.store, {"range": "30d", **params}, self.today)

    def test_a_shop_without_colours_gets_its_own_attribute_and_weights_in_order(self):
        d = self.build()
        self.assertFalse(d["has_colour"])
        self.assertEqual([r["name"] for r in d["rows"]], ["Bubuk / 250 g", "Biji / 500 g", "Bubuk / 1 kg"])
        self.assertEqual([c["name"] for c in d["extra_cards"]], ["Gilingan"])
        self.assertEqual({r["label"]: r["units"] for r in d["extra_cards"][0]["b"]["rows"]}, {"Bubuk": 5, "Biji": 2})
        self.assertEqual((d["rows_axis"], d["cols_axis"]), ("a:Gilingan", "ukuran"))   # no colours: Gilingan x Ukuran
        self.assertEqual(sorted(["1 kg", "500 g", "250 g", "100 ml", "1 L"], key=size_analysis.size_order),
            ["100 ml", "250 g", "500 g", "1 kg", "1 L"])
        ground = self.build(atribut="Gilingan=Bubuk")
        self.assertEqual(ground["units"], 5)
        self.assertEqual(ground["attribute_choices"], [("Gilingan", "Biji"), ("Gilingan", "Bubuk")])
        one = self.build(varian=str(self.v[("500 g", "Biji")].pk))
        self.assertEqual((one["units"], one["variant_label"]), (2, "Biji / 500 g"))
        self.client.force_login(self.owner)
        page = self.client.get(reverse("merchant-analysis-dashboard") + "?range=30d").content.decode()
        self.assertIn("Gilingan terlaris", page)
        self.assertIn("Matriks gilingan × ukuran", page)
        self.assertNotIn("Warna terlaris", page)
        self.assertNotIn("Tanpa varian", page)


class SizeRunTests(SizeAnalysisTests):
    """Kurva ukuran & ukuran putus, worked example. On top of the sales above, the last 17 Hitam 42 sell today, so
    Hitam sold 40 x1, 41 x5, 42 x20 = 26 in 30 days and 42 is gone while 40 and 41 are still on the shelf.
    Seri 12 by share: 42 = 76,9% → 9,23, 41 = 19,2% → 2,31, 40 = 3,8% → 0,46; whole parts 9 + 2 + 0 = 11, the one
    piece left goes to the biggest remainder (40: 0,46), so 40:1 · 41:2 · 42:9. 42 is ukuran putus with 77% of the
    artikel's sales at risk."""

    def test_size_curve_seri_and_broken_size_run(self):
        from apps.channels import size_runs
        self.sell([(("Hitam", "42"), 17)])
        data = size_runs.build(self.store, {"range": "30d"}, self.today)
        hitam = next(a for a in data["articles"] if a["colour"] == "Hitam")
        self.assertEqual((hitam["label"], hitam["units"]), ("Sepatu · Hitam", 26))
        self.assertEqual([z["size"] for z in hitam["sizes"]], ["40", "41", "42"])
        self.assertEqual(hitam["seri_text"], "40:1 · 41:2 · 42:9")
        self.assertEqual(hitam["broken_text"], "42")
        self.assertAlmostEqual(hitam["at_risk"], 76.92, places=1)
        forty_two = hitam["sizes"][2]
        self.assertEqual((forty_two["stock"], forty_two["sell_through"]), (0, 100.0))
        self.assertEqual([a["label"] for a in data["broken"]], ["Sepatu · Hitam"])
        putih = next(a for a in data["articles"] if a["colour"] == "Putih")
        self.assertEqual((putih["units"], putih["broken"], putih["seri_text"]), (2, [], "41:12"))
        self.assertTrue(putih["few"])                                   # 2 sold: too little to trust
        self.assertEqual(size_runs.build(self.store, {"range": "30d", "seri": "6"}, self.today)["articles"][0][
            "seri_text"], "41:1 · 42:5")                                  # 6 x 3,8% = 0,23: 40 gets none
        self.assertEqual(size_runs.seri({"S": 1, "M": 1, "L": 1}, 12), {"S": 4, "M": 4, "L": 4})
        self.client.force_login(self.owner)
        url = reverse("merchant-analysis-dashboard") + "?range=30d"
        page = self.client.get(url).content.decode()
        self.assertIn("Kurva ukuran per artikel", page)
        self.assertIn("1 artikel ukuran putus", page)
        drawer = self.client.get(url + f"&detail=produk,warna&dv={self.sepatu.pk}|Hitam").content.decode()
        self.assertIn("Kurva ukuran & stok per ukuran", drawer)
        self.assertNotIn("Ukuran untuk warna", drawer)                 # the size run already shows it
        listing = self.client.get(url + "&detail=list&dv=artikel").content.decode()
        self.assertIn("Kurva ukuran semua artikel", listing)
        csv_text = self.client.get(url + "&format=csv&view=ukuran").content.decode("utf-8-sig")
        self.assertIn("Sepatu · Hitam;Sepatu;Hitam;42;20;76.9;0;100.0;9;ya;42", csv_text)
        from apps.channels import analysis_export
        pack = analysis_export.workbook(self.store, analysis_export.collect(self.store, {"range": "30d"}, self.today))
        sheet = pack["Kurva ukuran"]
        values = [c.value for row in sheet.iter_rows() for c in row]
        self.assertIn("Ukuran putus: 42", values)
        kaos_only = self.client.get(url + f"&produk={self.kaos.pk}").content.decode()
        self.assertNotIn('id="kurva-ukuran"', kaos_only)      # nothing sold in sizes: no panel

    def test_the_latest_campaign_is_on_the_dashboard(self):
        from django.utils import timezone

        from apps.channels import flash_sales
        from apps.channels.models import SalesChannel
        shop = SalesChannel.objects.create(store=self.store, platform="shopee", name="Shopee Toko")
        now = timezone.now()
        flash_sales.save(self.store, channel_id=shop.pk, name="Harbolnas 12.12", starts_at=now + datetime.timedelta(days=1),
            ends_at=now + datetime.timedelta(days=1, hours=2), extra_fee_pct="5")
        self.client.force_login(self.owner)
        page = self.client.get(reverse("merchant-analysis-dashboard") + "?range=30d").content.decode()
        self.assertIn('id="flash-sale"', page)
        self.assertIn("Harbolnas 12.12", page)
        self.assertIn("Akan datang", page)
