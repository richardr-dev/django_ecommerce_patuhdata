"""Early-payment terms "2/10 n/30" (2026-12-10, sales module gap list)."""
from datetime import timedelta
from decimal import Decimal

from django.urls import reverse
from test_sales_docs import Base

from apps.tax import early_pay
from apps.tax.models import Invoice
from apps.tax.sales import create_sales_invoice


class EarlyPayTests(Base):
    def make(self, **terms):
        self.kabel.stock = 50
        self.kabel.save()
        return create_sales_invoice(self.store, lines=[{"product": self.kabel, "qty": 10, "unit_price": Decimal(100_000)}],
            buyer_name="Budi", customer=self.customer, on_credit=True, issued_on=self.today,
            due_date=self.today + timedelta(days=30), **terms)

    def test_worked_example_two_ten_net_thirty(self):
        # 10 x 100.000 + PPN 110.000 = 1.110.000; 2% of what is owed = 22.200, of which PPN 2.200.
        invoice = self.make(early_pay_percent=Decimal(2), early_pay_days=10)
        self.assertEqual(invoice.total, Decimal(1_110_000))
        self.assertEqual(early_pay.label(invoice), "2/10 n/30")
        self.assertEqual(early_pay.available(invoice, self.today), Decimal(22_200))
        note = early_pay.apply(invoice, self.today, actor=self.owner)
        self.assertEqual((note.subtotal, note.tax, note.total), (Decimal(20_000), Decimal(2_200), Decimal(22_200)))
        invoice = Invoice.objects.get(pk=invoice.pk)
        self.assertEqual(invoice.amount_due, Decimal(1_087_800))
        self.assertIsNotNone(early_pay.taken(invoice))

    def test_refused_twice_after_the_deadline_and_without_terms(self):
        invoice = self.make(early_pay_percent=Decimal(2), early_pay_days=10)
        with self.assertRaises(early_pay.EarlyPayError):
            early_pay.apply(invoice, self.today + timedelta(days=11), actor=self.owner)
        early_pay.apply(invoice, self.today + timedelta(days=10), actor=self.owner)
        with self.assertRaises(early_pay.EarlyPayError):
            early_pay.apply(invoice, self.today, actor=self.owner)
        plain = self.make(early_pay_percent=Decimal(0))
        with self.assertRaises(early_pay.EarlyPayError):
            early_pay.apply(plain, self.today, actor=self.owner)

    def test_terms_come_from_the_customer_and_a_typed_zero_overrides(self):
        self.customer.early_pay_percent, self.customer.early_pay_days = Decimal("1.5"), 7
        self.customer.save()
        inherited = self.make()
        self.assertEqual((inherited.early_pay_percent, inherited.early_pay_days), (Decimal("1.50"), 7))
        none = self.make(early_pay_percent=Decimal(0))
        self.assertEqual((none.early_pay_percent, none.early_pay_days), (Decimal(0), None))

    def test_percent_without_days_is_refused(self):
        with self.assertRaises(early_pay.EarlyPayError):
            early_pay.clean_terms(Decimal(2), None)

    def test_the_invoice_page_button_applies_it_once(self):
        invoice = self.make(early_pay_percent=Decimal(2), early_pay_days=10)
        self.client.force_login(self.owner)
        url = reverse("merchant-invoice-detail", kwargs={"invoice_id": invoice.id})
        page = self.client.get(url)
        self.assertContains(page, "Terapkan diskon bayar cepat")
        self.client.post(url, {"action": "early_pay"})
        self.assertEqual(Invoice.objects.get(pk=invoice.pk).amount_due, Decimal(1_087_800))
        self.assertNotContains(self.client.get(url), "Terapkan diskon bayar cepat")

    def test_the_terms_print_on_every_buyer_document(self):
        """2,5/10 n/30 issued today: the discount applies until today + 10 days; the PDF, the invoice page and the
        buyer link all say so in the buyer's words."""
        from django.template.loader import render_to_string
        invoice = self.make(early_pay_percent=Decimal("2.5"), early_pay_days=10)
        self.assertEqual((invoice.early_pay_label, invoice.early_pay_percent_shown), ("2.5/10 n/30", "2,5"))
        self.assertEqual(invoice.early_pay_until, self.today + timedelta(days=10))
        self.client.force_login(self.owner)
        until = (self.today + timedelta(days=10)).strftime("%d")
        pdf = render_to_string("merchant/invoice_pdf.html", {"invoices": [invoice]})
        page = self.client.get(reverse("merchant-invoice-detail", kwargs={"invoice_id": invoice.id})).content.decode()
        for html in (pdf, page):
            self.assertIn("2.5/10 n/30", html)
            self.assertIn("diskon 2,5% bila lunas s.d. " + until, html)
        plain = self.make()
        self.assertNotIn("Syarat Bayar", render_to_string("merchant/invoice_pdf.html", {"invoices": [plain]}))
        self.assertIsNone(plain.early_pay_until)
