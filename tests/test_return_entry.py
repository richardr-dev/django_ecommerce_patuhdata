"""A return can be started where people look for it: the invoice, the returns list, and Buat baru."""
from django.urls import reverse
from test_sales_docs import Base

from apps.orders.models import ReturnRequest


class ReturnEntryTests(Base):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.owner)
        self.inv = self.invoice(kabel=2, credit=True)
        self.line = self.inv.order.items.get()

    def test_invoice_page_offers_retur_barang_and_records_it(self):
        url = reverse("merchant-invoice-detail", args=[self.inv.pk])
        page = self.client.get(url)
        self.assertContains(page, 'data-open="return-dialog"')
        self.assertContains(page, reverse("merchant-return-create", args=[self.inv.order.id]))
        response = self.client.post(reverse("merchant-return-create", args=[self.inv.order.id]),
            {"order_item": self.line.pk, "request_type": "return_refund", "reason": "defective",
             "quantity": "1", "next": url})
        ret = ReturnRequest.objects.get(order=self.inv.order)
        self.assertRedirects(response, reverse("merchant-return-detail", args=[ret.pk]))
        self.assertEqual((ret.quantity, ret.status), (1, "requested"))
        self.assertContains(self.client.get(url), f"#{ret.pk}</b>")   # the dialog names the open return

    def test_no_line_is_refused_and_goes_back_to_the_invoice(self):
        url = reverse("merchant-invoice-detail", args=[self.inv.pk])
        response = self.client.post(reverse("merchant-return-create", args=[self.inv.order.id]),
            {"order_item": "", "next": url})
        self.assertRedirects(response, url)
        self.assertFalse(ReturnRequest.objects.exists())

    def test_next_outside_the_back_office_is_ignored(self):
        response = self.client.post(reverse("merchant-return-create", args=[self.inv.order.id]),
            {"order_item": "", "next": "https://evil.example/"})
        self.assertRedirects(response, reverse("merchant-order-detail", args=[self.inv.order.id]))

    def test_returns_list_has_catat_retur_and_finds_the_invoice(self):
        self.assertContains(self.client.get(reverse("merchant-returns")), 'data-open="ret-start"')
        response = self.client.get(reverse("merchant-return-start"), {"q": self.inv.number.lower()})
        self.assertRedirects(response, reverse("merchant-invoice-detail", args=[self.inv.pk]) + "?retur=1")
        page = self.client.get(reverse("merchant-invoice-detail", args=[self.inv.pk]) + "?retur=1")
        self.assertContains(page, "data-autoopen")

    def test_unknown_number_says_so(self):
        response = self.client.get(reverse("merchant-return-start"), {"q": "TIDAK-ADA"}, follow=True)
        self.assertContains(response, "tidak ditemukan")

    def test_void_invoice_has_no_return_button(self):
        from apps.tax.posting import void_invoice
        void_invoice(self.inv, actor=self.owner)
        page = self.client.get(reverse("merchant-invoice-detail", args=[self.inv.pk]))
        self.assertNotContains(page, 'data-open="return-dialog"')
