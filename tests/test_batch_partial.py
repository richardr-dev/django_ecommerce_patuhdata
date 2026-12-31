"""Impor penjualan dari Excel, made easier for a real file (user, 2026-12-19: "continue improving this", after
FUFUFAFA's June-October file was held back by 14 unknown SKUs in 26 of 320 orders):

- "Tanggal yang diimpor" takes a date range, so a whole year's file goes in up to a cut-off;
- "Buat yang siap" makes the orders that are ready and leaves the ones to fix for the next upload of the same file
  (made orders are then skipped as already invoiced);
- an unknown SKU can be added as a new product from the page (name, price, optional cost);
- the catalog prices used where the file has no price are listed per SKU before Buat."""
from datetime import timedelta
from decimal import Decimal

from django.contrib.auth.models import User
from django.urls import reverse
from test_sales_docs import Base

from apps.catalog.models import InventoryLevel, Product
from apps.settlements.models import ConsignmentPartner, PartnerProductPrice
from apps.shops.models import StoreStaff
from apps.tax import invoice_batch as batch
from apps.tax.models import Invoice, InvoiceBatchJob

D = Decimal


class PartialImportTests(Base):
    url = reverse("merchant-invoice-batch")

    def setUp(self):
        super().setUp()
        self.client.force_login(self.owner)

    def day(self, days_ago):
        return (self.today - timedelta(days=days_ago)).strftime("%d/%m/%Y")

    def post(self, rows, action="preview", **extra):
        return self.client.post(self.url, {"cara": "tempel", "rows": rows, "action": action,
            "idem": f"k-{action}-{Invoice.objects.count()}-{len(extra)}", **extra})

    def test_only_the_orders_inside_the_dates_chosen_are_made(self):
        rows = f"A;Budi;{self.day(40)};;KBL;1;100000\nB;Budi;{self.day(5)};;KBL;1;100000\n"
        cut = (self.today - timedelta(days=10)).isoformat()
        plans = batch.parse_paste(self.store, rows, dates=(None, self.today - timedelta(days=10)))
        self.assertEqual([(p.reference, p.keep_reason) for p in plans], [("A", ""), ("B", batch.OUT_OF_RANGE)])
        summary = batch.summary(plans)
        self.assertEqual((summary["count"], summary["out_of_range"], summary["invoiced"]), (1, 1, 0))
        self.assertEqual(summary["first_date"], self.today - timedelta(days=40))
        page = self.post(rows, date_to=cut)
        self.assertContains(page, "Tanggal yang diimpor")
        self.assertContains(page, "di luar tanggal yang dipilih dilewati")
        self.post(rows, action="create", date_to=cut)
        self.assertEqual(list(Invoice.objects.values_list("order__external_order_id", flat=True)), ["A"])

    def test_the_ready_orders_are_made_and_the_rest_wait_for_the_corrected_file(self):
        """One unknown SKU used to hold back every order. "Buat yang siap" makes A; B waits. The SKU is then added
        as a product from the page, and the same file again makes B only."""
        self.store.allow_negative_stock = True
        self.store.save(update_fields=["allow_negative_stock"])
        rows = "A;Budi;;;KBL;2;\nB;Sari;;;M2602-40;1;\n"
        page = self.post(rows)
        self.assertContains(page, "Buat 1 yang siap, lewati 1")
        self.assertNotContains(page, 'id="ib-make"')          # the all-or-nothing button stays hidden
        self.assertContains(page, "atau produk baru: nama")
        self.post(rows, action="create_ready")
        self.assertEqual(list(Invoice.objects.values_list("order__external_order_id", flat=True)), ["A"])
        self.post(rows, action="aliases", alias_from_0="M2602-40", alias_to_0="", new_name_0="Sepatu M2602 40",
            new_price_0="350000", new_cost_0="200000")
        shoe = Product.objects.get(store=self.store, sku="M2602-40")
        self.assertEqual((shoe.name, shoe.price, shoe.cost_price), ("Sepatu M2602 40", D(350_000), D(200_000)))
        self.assertTrue(InventoryLevel.objects.filter(product=shoe).exists())   # counted, never untracked
        page = self.post(rows)
        self.assertContains(page, "Buat 1 invoice")
        self.post(rows, action="create")
        self.assertEqual(sorted(Invoice.objects.values_list("order__external_order_id", flat=True)), ["A", "B"])
        self.assertEqual(Invoice.objects.get(order__external_order_id="B").items.get().product, shoe)

    def test_a_large_run_leaves_the_orders_to_fix_in_the_worker_too(self):
        rows = "\n".join(f"R-{n:03d};Budi;;;KBL;1;100000" for n in range(45)) + "\nR-999;Budi;;;ZZ-9;1;\n"
        self.post(rows, action="create_ready")
        job = InvoiceBatchJob.objects.get()
        self.assertTrue(job.options["skip_bad"])
        batch.run_jobs(seconds=120)
        job.refresh_from_db()
        self.assertEqual((job.status, job.made), ("done", 45))
        self.assertFalse(Invoice.objects.filter(order__external_order_id="R-999").exists())

    def test_the_catalog_prices_used_are_listed_before_buat(self):
        rows = "A;Budi;;;KBL;2;\nB;Budi;;;KBL;1;\nC;Budi;;;LMP;3;45000\n"
        found = batch.price_rows(batch.parse_paste(self.store, rows))
        self.assertEqual([(r["sku"], r["qty"], r["low"], r["value"]) for r in found],
            [("KBL", D(3), D(100_000), D(300_000))])           # LMP had its price in the file
        self.assertContains(self.post(rows), "Harga dari katalog (1 SKU)")

    def test_a_new_product_is_refused_whole_when_one_row_is_wrong(self):
        with self.assertRaisesMessage(batch.BatchError, "isi harga jual"):
            batch.add_products(self.store, [("N-1", "Baru", "50000", ""), ("N-2", "Tanpa harga", "", "")])
        with self.assertRaisesMessage(batch.BatchError, "sudah ada"):
            batch.add_products(self.store, [("kbl", "Kabel lagi", "1000", "")])
        self.assertFalse(Product.objects.filter(sku__startswith="N-").exists())

    def test_only_people_who_may_edit_products_add_one(self):
        finance = User.objects.create_user("sd-finance", password="x")
        StoreStaff.objects.create(store=self.store, user=finance, role="finance")
        self.client.force_login(finance)
        rows = "B;Sari;;;M2602-40;1;\n"
        self.assertEqual(self.client.get(self.url).status_code, 200)   # finance imports sales (sales.edit)
        self.assertNotContains(self.post(rows), "atau produk baru: nama")
        self.post(rows, action="aliases", alias_from_0="M2602-40", new_name_0="X", new_price_0="1000")
        self.assertFalse(Product.objects.filter(sku="M2602-40").exists())

    def test_a_models_size_codes_become_one_product_with_sizes(self):
        """FUFUFAFA's unknown codes were sizes (M2602-36 … M2602-41): one product M2602 with a size per code, each
        keeping the file's code as its SKU, is the SKU rule; a code without a size part is added on its own."""
        self.store.allow_negative_stock = True
        self.store.save(update_fields=["allow_negative_stock"])
        self.assertEqual(batch.size_groups(["M2602-40", "M2602-38", "W2901-39", "ZZ"]),
            [{"parent": "M2602", "sizes": [("38", "M2602-38"), ("40", "M2602-40")]},
             {"parent": "W2901", "sizes": [("39", "W2901-39")]}])
        rows = "A;Budi;;;M2602-40;1;\nB;Sari;;;M2602-38;2;\n"
        page = self.post(rows)
        self.assertContains(page, "buat satu produk berukuran")
        self.post(rows, action="aliases", alias_from_0="M2602-40", alias_from_1="M2602-38",
            grp_codes_0="M2602-38|M2602-40", grp_name_0="Sepatu M2602", grp_price_0="350000", grp_cost_0="200000")
        shoe = Product.objects.get(store=self.store, sku="M2602")
        self.assertEqual(sorted(shoe.variants.values_list("sku", "price")),
            [("M2602-38", D(350_000)), ("M2602-40", D(350_000))])
        self.assertEqual(Product.objects.filter(store=self.store, sku__startswith="M2602-").count(), 0)
        self.post(rows, action="create")
        sold = Invoice.objects.get(order__external_order_id="B").items.get()
        self.assertEqual((sold.product, sold.variant.sku, sold.quantity), (shoe, "M2602-38", 2))
        with self.assertRaisesMessage(batch.BatchError, "sudah dipakai"):
            batch.add_sized_products(self.store, [("M2602", [("41", "M2602-41")], "Lagi", "1000", "")])

    def test_an_item_without_a_cost_sold_beyond_the_shelf_is_named_in_periksa(self):
        """Stok minus needs a harga pokok, so Buat refused the whole file for a new product added without one
        after Periksa had said it was ready. Periksa now marks that invoice; "Buat yang siap" makes the rest."""
        self.store.allow_negative_stock = True
        self.store.save(update_fields=["allow_negative_stock"])
        rows = "A;Budi;;;KBL;1;100000\nB;Sari;;;M2602-40;1;\n"
        self.post(rows, action="aliases", alias_from_0="M2602-40", alias_to_0="", new_name_0="Sepatu M2602 40",
            new_price_0="350000")
        page = self.post(rows)
        self.assertContains(page, "harga pokok belum diisi, jadi tidak bisa dijual melebihi stok: Sepatu M2602 40")
        self.assertContains(page, "tanpa harga pokok")
        self.assertContains(page, "Buat 1 yang siap, lewati 1")
        self.post(rows, action="create_ready")
        self.assertEqual(list(Invoice.objects.values_list("order__external_order_id", flat=True)), ["A"])
        Product.objects.filter(store=self.store, sku="M2602-40").update(cost_price=D(200_000))
        self.assertContains(self.post(rows), "Buat 1 invoice")

    def test_a_mitra_sale_without_a_price_takes_the_mitra_price(self):
        """FUFUFAFA's sheet has no Penjualan; its mitra ABShop's orders were priced at retail. Like "Jual ke mitra"
        on the invoice form, a mitra's sale takes the mitra's own price, else the product's Harga mitra."""
        partner = ConsignmentPartner.objects.create(store=self.store, name="ABShop")
        PartnerProductPrice.objects.create(partner=partner, product=self.kabel, price=D(70_000))
        Product.objects.filter(pk=self.lampu.pk).update(ab_shop_price=D(35_000))
        rows = "A;Budi;;;KBL;2;\nA;Budi;;;LMP;1;\nB;Sari;;;KBL;1;\nC;Rina;;;KBL;1;\n"
        rows = rows.replace("A;Budi;;;KBL;2;", "A;Budi;;;KBL;2;;;;;Shopee ABShop").replace(
            "A;Budi;;;LMP;1;", "A;Budi;;;LMP;1;;;;;Shopee ABShop").replace("C;Rina;;;KBL;1;", "C;Rina;;;KBL;1;;;;;TV AB Shop")
        plans = {p.reference: p for p in batch.parse_paste(self.store, rows)}
        self.assertEqual([D(line["unit_price"]) for line in plans["A"].lines], [D(70_000), D(35_000)])
        self.assertEqual(D(plans["B"].lines[0]["unit_price"]), D(100_000))       # no mitra: retail
        self.assertEqual(D(plans["C"].lines[0]["unit_price"]), D(70_000))        # "AB Shop" spelled apart
        prices = {(r["sku"], r["basis"]): r["high"] for r in batch.price_rows(plans.values())}
        self.assertEqual(prices, {("KBL", "Harga mitra ABShop"): D(70_000), ("LMP", "Harga mitra ABShop"): D(35_000),
            ("KBL", "Harga jual"): D(100_000)})
        self.assertContains(self.post(rows), "Harga mitra ABShop")

    def test_a_mitra_sale_at_retail_because_no_mitra_price_is_flagged(self):
        """A mitra sale falls back to retail when neither the mitra's own price nor the product's Harga mitra is
        filled in. That is almost always a price not entered yet (PT Sinar's ABShop rows), so Periksa says so."""
        ConsignmentPartner.objects.create(store=self.store, name="ABShop")
        rows = "A;Budi;;;KBL;2;;;;;Shopee ABShop\nB;Sari;;;KBL;1;\n"
        plans = list(batch.parse_paste(self.store, rows))
        flagged = {(r["sku"], r["basis"], r["mitra_missing"]) for r in batch.price_rows(plans)}
        self.assertEqual(flagged, {("KBL", batch.MITRA_AT_RETAIL, True), ("KBL", "Harga jual", False)})
        page = self.post(rows)
        self.assertContains(page, 'id="ib-mitra-retail"')
        self.assertContains(page, "1 SKU dijual ke mitra dengan harga jual")
        Product.objects.filter(pk=self.kabel.pk).update(ab_shop_price=D(70_000))
        self.assertNotContains(self.post(rows), 'id="ib-mitra-retail"')

    def test_a_mitra_sale_is_named_on_the_invoice_and_the_contoh_shows_it_priced_by_harga_mitra(self):
        """The invoice page says which mitra bought (with its Laporan tagihan mitra), the list marks the row, and the
        template's Contoh has a mitra row without Penjualan, priced from Harga mitra as the explanation says."""
        from apps.tax import sales_template
        partner = ConsignmentPartner.objects.create(store=self.store, name="ABShop")
        Product.objects.filter(pk=self.kabel.pk).update(ab_shop_price=D(70_000))
        self.post("A;Budi;;;KBL;2;;;;;Shopee ABShop\n", action="create")
        invoice = Invoice.objects.get()
        self.assertEqual(invoice.order.consignment_partner, partner)
        self.assertEqual(invoice.subtotal, D(140_000))
        page = self.client.get(reverse("merchant-invoice-detail", args=[invoice.pk]))
        self.assertContains(page, "<span>Mitra</span>", html=False)
        self.assertContains(page, reverse("partner-statement", args=[partner.pk]))
        self.assertContains(self.client.get(reverse("merchant-sales-invoices")), "Mitra ABShop")
        mitra_rows = [row for row, why in sales_template.examples(self.store) if row[9] == "Shopee ABShop"]
        self.assertEqual(len(mitra_rows), 1)
        self.assertEqual(mitra_rows[0][11], "")           # no Penjualan: Harga mitra is used

    def test_the_sku_list_of_the_template_shows_what_each_mitra_pays(self):
        """Daftar SKU adds a Harga mitra column per mitra: its own price, else the product's Harga mitra, else
        "harga jual" (the row is then priced at retail, which Periksa warns about)."""
        import io

        from openpyxl import load_workbook

        from apps.tax import sales_template
        partner = ConsignmentPartner.objects.create(store=self.store, name="ABShop")
        PartnerProductPrice.objects.create(partner=partner, product=self.kabel, price=D(70_000))
        Product.objects.filter(pk=self.lampu.pk).update(ab_shop_price=D(35_000))
        Product.objects.create(store=self.store, name="Steker", sku="STK", slug="steker", price=D(20_000))
        sheet = load_workbook(io.BytesIO(sales_template.build(self.store)))["Daftar SKU"]
        rows = list(sheet.iter_rows(values_only=True))
        self.assertEqual(rows[0][4], "Harga mitra ABShop")
        by_sku = {row[0]: row[4] for row in rows[1:]}
        self.assertEqual(by_sku["KBL"], 70_000)
        self.assertEqual(by_sku["LMP"], 35_000)
        self.assertEqual(by_sku["STK"], "harga jual")

    def test_a_mitra_invoice_shows_harga_jual_beside_harga_mitra(self):
        """On a mitra's invoice the page has Harga jual (today's catalog price, screen only) and Harga mitra columns,
        marks a line without harga mitra, and totals the difference. Nothing of it on an ordinary invoice."""
        ConsignmentPartner.objects.create(store=self.store, name="ABShop")
        Product.objects.filter(pk=self.kabel.pk).update(ab_shop_price=D(70_000))
        self.post("A;Budi;;;KBL;2;;;;;Shopee ABShop\nA;Budi;;;LMP;1;;;;;Shopee ABShop\nB;Sari;;;KBL;1;\n",
            action="create")
        mitra, own = Invoice.objects.get(order__external_order_id="A"), Invoice.objects.get(order__external_order_id="B")
        page = self.client.get(reverse("merchant-invoice-detail", args=[mitra.pk]))
        self.assertContains(page, ">Harga jual</th>", html=False)
        self.assertContains(page, ">Harga mitra</th>", html=False)
        self.assertContains(page, "harga mitra belum diisi")             # LMP has none: sold at retail
        self.assertEqual(page.context["mitra_gap"], D(60_000))         # (100.000 − 70.000) × 2 + 0
        plain = self.client.get(reverse("merchant-invoice-detail", args=[own.pk]))
        self.assertContains(plain, ">Harga satuan</th>", html=False)
        self.assertNotContains(plain, ">Harga jual</th>", html=False)
        self.assertIsNone(plain.context["mitra_gap"])
