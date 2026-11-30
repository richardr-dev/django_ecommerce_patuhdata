"""The company address reaches every invoice, and every package can set it (Tampilan invoice in Pengaturan)."""
from django.urls import reverse
from test_sales_docs import Base

from apps.billing import modules
from apps.tax.models import Invoice, TaxProfile


class SellerAddressTests(Base):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.owner)
        TaxProfile.objects.filter(store=self.store).update(address="")
        self.inv = self.invoice(kabel=1)
        Invoice.objects.filter(pk=self.inv.pk).update(seller_address="")
        self.inv.refresh_from_db()

    def test_missing_address_is_flagged_on_the_invoice(self):
        page = self.client.get(reverse("merchant-invoice-detail", args=[self.inv.pk]))
        self.assertContains(page, "Alamat perusahaan belum diisi")

    def test_saved_address_shows_on_an_invoice_issued_without_one(self):
        response = self.client.post(reverse("merchant-invoice-style"), {"address": "Jl. Melati 7, Bandung",
            "invoice_show_name": "on", "invoice_accent": "#1a66d9", "invoice_footer": ""})
        self.assertRedirects(response, reverse("merchant-invoice-style"))
        self.assertEqual(TaxProfile.objects.get(store=self.store).address, "Jl. Melati 7, Bandung")
        for name, args in (("merchant-invoice-detail", [self.inv.pk]), ("merchant-invoice-pdf", [self.inv.pk])):
            page = self.client.get(reverse(name, args=args), {"format": "html"})
            if page.get("Content-Type", "").startswith("text/html"):
                self.assertContains(page, "Jl. Melati 7, Bandung")
        self.assertNotContains(self.client.get(reverse("merchant-invoice-detail", args=[self.inv.pk])),
            "Alamat perusahaan belum diisi")

    def test_an_issued_address_is_kept(self):
        Invoice.objects.filter(pk=self.inv.pk).update(seller_address="Alamat lama")
        TaxProfile.objects.filter(store=self.store).update(address="Alamat baru")
        self.inv.refresh_from_db()
        self.assertEqual(self.inv.seller_address_shown, "Alamat lama")

    def test_starter_can_open_tampilan_invoice(self):
        self.assertTrue(modules.path_open(reverse("merchant-invoice-style")))
