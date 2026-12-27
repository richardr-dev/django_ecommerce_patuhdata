"""Sales split by mitra: the invoice list and every sales report filter "Ke mitra" / "Bukan mitra", combined
with a channel (Shopee mitra against Shopee non-mitra)."""
from django.urls import reverse
from test_sales_docs import Base

from apps.channels.invoice_recap import invoice_recap
from apps.channels.reporting import sales_report
from apps.settlements.models import ConsignmentPartner


class MitraSplitTests(Base):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.owner)
        self.partner = ConsignmentPartner.objects.create(store=self.store, name="Mitra Jaya")
        self.via_mitra = self.invoice(kabel=2)
        self.direct = self.invoice(kabel=1)
        for inv, partner in ((self.via_mitra, self.partner), (self.direct, None)):
            inv.order.channel, inv.order.consignment_partner = "shopee", partner
            inv.order.save(update_fields=["channel", "consignment_partner"])

    def listed(self, **params):
        page = self.client.get(reverse("merchant-sales-invoices"), params)
        return {o.invoice.number for o in page.context["orders"] if getattr(o, "invoice", None)}, page

    @staticmethod
    def cells(page):
        return {cell["value"]: cell for row in page.context["origin"]["rows"] for cell in row["cells"]}

    def ticked(self, page):
        return {value for value, cell in self.cells(page).items() if cell["active"]}

    def test_a_mitra_sale_keeps_the_marketplace_and_each_box_shows_its_own_sales(self):
        from apps.tax.sales import create_sales_invoice
        def sold(channel, partner=None):
            return create_sales_invoice(self.store, lines=[{"description": "Jasa", "qty": 1, "unit_price": 1000}],
                buyer_name="Budi", channel=channel, partner=partner, actor=self.owner)
        on_shopee, on_toped, chat = (sold(c, self.partner) for c in ("shopee", "tokopedia", "manual"))
        own_toped, own_tiktok = sold("tokopedia"), sold("tiktok_shop")
        self.assertEqual((on_shopee.order.channel, on_shopee.order.ab_shop_source, on_shopee.order.sold_on),
            ("abshop", "shopee", "Shopee"))
        self.assertEqual((chat.order.ab_shop_source, chat.order.sold_on), ("", "Langsung"))
        expect = {"mitra:shopee": {on_shopee, self.via_mitra}, "mitra:tokopedia": {on_toped}, "mitra:manual": {chat},
            "sendiri:shopee": {self.direct}, "sendiri:tokopedia": {own_toped}, "sendiri:tiktok_shop": {own_tiktok},
            "mitra": {on_shopee, on_toped, chat, self.via_mitra}, "sendiri": {self.direct, own_toped, own_tiktok}}
        _all, page = self.listed()
        counts = self.cells(page)
        for value, invoices in expect.items():
            rows, narrowed = self.listed(asal=value)
            self.assertEqual(rows, {i.number for i in invoices}, value)
            self.assertEqual(counts[value]["count"], len(invoices), value)
            self.assertEqual(self.cells(narrowed)[value]["count"], len(invoices), value)   # the boxes keep their numbers
            self.assertEqual(self.ticked(narrowed), {value})
        both, page = self.listed(asal=["mitra:shopee", "sendiri:tokopedia"])
        self.assertEqual(both, {on_shopee.number, self.via_mitra.number, own_toped.number})
        self.assertContains(page, "Shopee mitra + Tokopedia toko sendiri")
        self.assertIn("asal=mitra%3Ashopee&asal=sendiri%3Atokopedia", page.context["filter_query"])
        self.assertEqual(self.listed(channel="shopee", jenis="mitra")[0], {on_shopee.number, self.via_mitra.number})
        csv = self.client.get(reverse("merchant-invoices-csv"), {"asal": "mitra:tokopedia"}).content.decode()
        self.assertIn(",Tokopedia,Mitra Jaya,", csv)
        self.assertNotIn("Toko sendiri", csv)
        self.assertEqual(len(self.listed(asal="junk:x")[0]), 7)
        # Duplikat starts with the same mitra and the same marketplace.
        copy = self.client.get(reverse("merchant-invoice-duplicate", args=[on_shopee.pk])).context["initial"]
        self.assertEqual((copy["channel"], copy["partner_id"]), ("shopee", self.partner.pk))

    def test_the_bottom_line_adds_up_the_whole_view(self):
        _rows, page = self.listed()
        grand = page.context["grand"]
        self.assertEqual((grand["count"], grand["total"]), (2, self.via_mitra.total + self.direct.total))
        self.assertEqual(grand["left"], page.context["outstanding"])
        self.assertContains(page, "Jumlah 2 invoice")

    def test_shopee_mitra_against_shopee_non_mitra(self):
        mitra, page = self.listed(channel="shopee", jenis="mitra")
        self.assertEqual(mitra, {self.via_mitra.number})
        self.assertEqual(self.ticked(page), {"mitra:shopee"})                     # an older link ticks the same box
        non, _page = self.listed(channel="shopee", jenis="non")
        self.assertEqual(non, {self.direct.number})
        both, _page = self.listed(channel="shopee")
        self.assertEqual(both, {self.via_mitra.number, self.direct.number})

    def test_the_reports_take_the_same_filter(self):
        def shopee(recap, code="shopee"):
            return next(r for r in recap["channels"] if r["channel"] == code)
        both = invoice_recap(self.store, self.today, self.today, today=self.today)
        mitra = invoice_recap(self.store, self.today, self.today, today=self.today, jenis="mitra")
        non = invoice_recap(self.store, self.today, self.today, today=self.today, jenis="non")
        self.assertEqual((shopee(mitra, "mitra:shopee")["net"], shopee(non)["net"]), (self.via_mitra.total, self.direct.total))
        # Own Shopee and what mitra sold on Shopee are two rows that add up, each linking to its own invoices.
        self.assertEqual({r["label"]: r["net"] for r in both["channels"]},
            {"Shopee": self.direct.total, "Mitra · Shopee": self.via_mitra.total})
        self.assertEqual(both["totals"]["net"], self.via_mitra.total + self.direct.total)
        self.assertEqual({c["label"] for c in both["month_channels"]}, {"Shopee", "Mitra · Shopee"})
        for box, invoice in (("mitra:shopee", self.via_mitra), ("sendiri:shopee", self.direct)):
            self.assertContains(self.client.get(reverse("merchant-channel-recap")), f"?asal={box}&")
            self.assertEqual(self.listed(asal=box)[0], {invoice.number})
        for inv in (self.via_mitra, self.direct):   # the margin report counts paid orders
            inv.order.status = "paid"
            inv.order.save(update_fields=["status"])
        report = {k: sales_report(self.store, self.today, self.today, jenis=k)["totals"]["orders"] for k in ("", "mitra", "non")}
        self.assertEqual((report["mitra"], report["non"], report[""]), (1, 1, 2))
        page = self.client.get(reverse("merchant-channel-recap"), {"period": "this_month", "jenis": "mitra"})
        self.assertNotContains(page, "Mitra vs bukan mitra")
        self.assertContains(page, "jenis=mitra&format=csv")
        self.assertContains(self.client.get(reverse("merchant-sales-overview")), 'name="jenis"')
        analytics = self.client.get(reverse("merchant-sales-analytics"), {"jenis": "non", "range": "30d"})
        self.assertContains(analytics, 'name="jenis" value="non" class="peer sr-only" checked')

    def test_the_list_always_offers_channel_and_mitra_and_hides_the_rare_shortcuts(self):
        ConsignmentPartner.objects.create(store=self.store, name="Mitra Tanpa Jual")
        _rows, page = self.listed(channel="tiktok_shop")
        html = page.content.decode()
        # Every marketplace is offered even with no sale on it, and every mitra even without a sale.
        for value in ("sendiri:shopee", "sendiri:tiktok_shop", "sendiri:tokopedia", "mitra:shopee", "mitra:tokopedia", "mitra"):
            self.assertIn(f'value="{value}"', html)
        self.assertIn("Mitra Tanpa Jual", html)
        mitra_chips = {chip["label"]: chip["count"] for chip in page.context["mitra_chips"]}
        self.assertEqual(mitra_chips, {"Mitra Jaya": 0, "Mitra Tanpa Jual": 0})   # counted within TikTok Shop
        shortcuts = html.split('class="si-shortcuts')[1].split("</nav>")[0]
        menu = shortcuts.split("Lainnya")[1]
        for rare in ("Rekap per channel", "Nota kredit", "Buat penawaran", "Invoice berulang", "Jejak audit"):
            self.assertIn(rare, menu)
            self.assertNotIn(rare, shortcuts.split("Lainnya")[0])
