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

    def test_shopee_mitra_against_shopee_non_mitra(self):
        mitra, page = self.listed(channel="shopee", jenis="mitra")
        self.assertEqual(mitra, {self.via_mitra.number})
        self.assertContains(page, 'name="jenis" value="mitra"')
        non, _page = self.listed(channel="shopee", jenis="non")
        self.assertEqual(non, {self.direct.number})
        both, _page = self.listed(channel="shopee")
        self.assertEqual(both, {self.via_mitra.number, self.direct.number})

    def test_the_reports_take_the_same_filter(self):
        def shopee(recap):
            return next(r for r in recap["channels"] if r["channel"] == "shopee")
        both = invoice_recap(self.store, self.today, self.today, today=self.today)
        mitra = invoice_recap(self.store, self.today, self.today, today=self.today, jenis="mitra")
        non = invoice_recap(self.store, self.today, self.today, today=self.today, jenis="non")
        self.assertEqual((shopee(mitra)["net"], shopee(non)["net"]), (self.via_mitra.total, self.direct.total))
        self.assertEqual(shopee(both)["net"], self.via_mitra.total + self.direct.total)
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
        for value in ('name="channel" value="shopee"', 'name="channel" value="tiktok_shop"',
                      'name="channel" value="tokopedia"', 'name="jenis" value="mitra"', "Mitra Tanpa Jual"):
            self.assertIn(value, html)
        mitra_chips = {chip["label"]: chip["count"] for chip in page.context["mitra_chips"]}
        self.assertEqual(mitra_chips, {"Mitra Jaya": 0, "Mitra Tanpa Jual": 0})   # counted within TikTok Shop
        shortcuts = html.split('class="si-shortcuts')[1].split("</nav>")[0]
        menu = shortcuts.split("Lainnya")[1]
        for rare in ("Rekap per channel", "Nota kredit", "Buat penawaran", "Invoice berulang", "Jejak audit"):
            self.assertIn(rare, menu)
            self.assertNotIn(rare, shortcuts.split("Lainnya")[0])
