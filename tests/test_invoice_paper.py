"""The classic invoice sheet: one look and one set of figures on the PDF, the buyer link and the print page."""
import re
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

from django.template.loader import render_to_string
from django.test import SimpleTestCase
from django.urls import reverse
from django.utils import timezone
from test_sales_docs import Base

from apps.integrations.models import StorePaymentSettings
from apps.shops.terbilang import rupiah
from apps.tax import services, sharing
from apps.tax.models import Invoice
from apps.tax.paper import invoice_pdf
from apps.tax.writeoff import write_off_invoice


class TerbilangTests(SimpleTestCase):
    def test_amounts_in_words(self):
        for amount, text in {
            0: "Nol rupiah", 1: "Satu rupiah", 10: "Sepuluh rupiah", 11: "Sebelas rupiah", 12: "Dua belas rupiah",
            20: "Dua puluh rupiah", 100: "Seratus rupiah", 111: "Seratus sebelas rupiah", 1000: "Seribu rupiah",
            1100: "Seribu seratus rupiah", 2015: "Dua ribu lima belas rupiah", 11000: "Sebelas ribu rupiah",
            100000: "Seratus ribu rupiah", 101000: "Seratus satu ribu rupiah", 222000: "Dua ratus dua puluh dua ribu rupiah",
            1000000: "Satu juta rupiah", 1001000: "Satu juta seribu rupiah",
            1250500: "Satu juta dua ratus lima puluh ribu lima ratus rupiah",
            3000000019: "Tiga miliar sembilan belas rupiah", 10 ** 12: "Satu triliun rupiah",
        }.items():
            self.assertEqual(rupiah(amount), text)

    def test_words_follow_the_printed_figure(self):
        self.assertEqual(rupiah(Decimal("999.50")), "Seribu rupiah")      # |rp prints Rp1.000
        self.assertEqual(rupiah(Decimal(-5000)), "Minus lima ribu rupiah")
        for value in ("", None, "abc", Decimal("NaN"), 10 ** 15):
            self.assertEqual(rupiah(value), "")


class InvoicePaperTests(Base):
    def copies(self, invoice):
        """The three copies a buyer can be given."""
        invoice = Invoice.objects.get(pk=invoice.pk)
        return {
            "pdf": render_to_string("merchant/invoice_pdf.html", {"invoices": [invoice]}),
            "print": render_to_string("tax/invoice.html", {"invoice": invoice}),
            "link": self.client.get(reverse("invoice-public", args=[sharing.ensure_token(invoice)])).content.decode(),
        }

    def test_every_copy_has_the_same_labels_and_words(self):
        invoice = self.invoice(kabel=2, credit=True)
        for name, html in self.copies(invoice).items():
            for text in ("Kepada Yth.", "Nama barang", "Banyaknya", "Harga satuan", "Terbilang:", rupiah(invoice.total),
                    "Sisa tagihan", invoice.number, "Belum lunas"):
                self.assertIn(text, html, f"{name}: {text}")
            for text in ("Penerima,", "Hormat kami", "ip-sign\""):      # nobody signs the bill
                self.assertNotIn(text, html, name)

    def test_an_unpaid_invoice_is_never_printed_as_paid(self):
        # The print page said "LUNAS" on every invoice, whatever its status (found 2026-12-28).
        invoice = self.invoice(kabel=1, credit=True)
        for name, html in self.copies(invoice).items():
            self.assertNotIn("LUNAS", html, name)
            self.assertNotIn(">Lunas<", html, name)
        services.record_payment(invoice, Decimal(1000), timezone.localdate(), "cash")
        for name, html in self.copies(invoice).items():
            self.assertIn("Dibayar sebagian", html, name)

    def test_an_invoice_paid_outside_shows_nothing_left_to_pay(self):
        invoice = self.invoice(kabel=1, credit=True)
        Invoice.objects.filter(pk=invoice.pk).update(status=Invoice.STATUS_PAID)
        for name, html in self.copies(invoice).items():
            self.assertIn(">Lunas<", html, name)
            self.assertNotIn("Saya sudah transfer", html, name)

    def test_the_rows_above_the_total_add_up_on_every_copy(self):
        invoice = self.invoice(kabel=1, credit=True)
        Invoice.objects.filter(pk=invoice.pk).update(other_charges=2500, rounding=-50)
        for name, html in self.copies(invoice).items():
            self.assertIn("Biaya lain", html, name)
            self.assertIn("Pembulatan", html, name)

    def test_the_staff_page_uses_the_same_form(self):
        self.client.force_login(self.owner)
        invoice = self.invoice(kabel=1, credit=True)
        page = self.client.get(reverse("merchant-invoice-detail", args=[invoice.pk]))
        for text in ("Kepada Yth.", "Terbilang:"):
            self.assertContains(page, text)

    def sheet(self, html):
        """The sheet alone, spaces evened out: what is around it differs per page."""
        start = html.index('<div class="ip-head">')
        rest = re.split(r"</article>|</div>\s*</body>", html[start:])[0]
        return re.sub(r"\s+", " ", rest).strip()

    def test_the_staff_page_the_link_and_the_pdf_show_the_same_sheet(self):
        invoice = self.invoice(kabel=2, lampu=3, credit=True)
        services.record_payment(invoice, Decimal(1000), timezone.localdate(), "cash")
        copies = {name: self.sheet(html) for name, html in self.copies(invoice).items()}
        self.client.force_login(self.owner)
        staff = self.sheet(self.client.get(reverse("merchant-invoice-detail", args=[invoice.pk])).content.decode())
        for name, sheet in copies.items():
            self.assertEqual(sheet, staff, name)

    def test_the_status_follows_the_money(self):
        def state(invoice):
            invoice = Invoice.objects.get(pk=invoice.pk)
            return invoice.paper_status, invoice.paper_stamp
        invoice = self.invoice(kabel=1)
        self.assertEqual(state(invoice), ("Belum lunas", ""))
        services.record_payment(invoice, Decimal(1000), timezone.localdate(), "cash")
        self.assertEqual(state(invoice), ("Dibayar sebagian", ""))
        invoice = Invoice.objects.get(pk=invoice.pk)
        services.record_payment(invoice, invoice.amount_due, timezone.localdate(), "cash")
        self.assertEqual(state(invoice), ("Lunas", "LUNAS"))

        late = self.invoice(kabel=1, days_ago=10, due_days=3)
        self.assertEqual(state(late), ("Belum lunas (lewat jatuh tempo)", ""))
        write_off_invoice(late, reason="Pelanggan tutup")
        self.assertEqual(state(late), ("Dihapuskan", ""))      # no money came in, so no LUNAS

        cancelled = self.invoice(kabel=1)
        Invoice.objects.filter(pk=cancelled.pk).update(status=Invoice.STATUS_VOID)
        self.assertEqual(state(cancelled), ("Dibatalkan", "DIBATALKAN"))

    def test_the_bank_account_is_printed_once_and_only_while_there_is_something_to_pay(self):
        from apps.accounting.bank import add_bank_account
        from apps.accounting.models import BankAccount
        BankAccount.objects.filter(store=self.store).update(account_number="")
        account = BankAccount.objects.filter(store=self.store).first() or add_bank_account(self.store, name="BCA Toko")
        BankAccount.objects.filter(pk=account.pk).update(account_number="527-000-1234", is_active=True)
        invoice = self.invoice(kabel=1)
        for name, html in self.copies(invoice).items():
            self.assertEqual(self.sheet(html).count("527-000-1234"), 1, name)
            self.assertNotIn("a.n.", self.sheet(html), name)      # the account's label is not its holder
        StorePaymentSettings.objects.update_or_create(store=self.store, defaults={
            "bank_account_number": "5270001234", "bank_account_holder": "CV Contoh Jaya"})
        self.assertIn("527-000-1234 a.n. CV Contoh Jaya", self.sheet(self.copies(invoice)["pdf"]))
        profile = services.tax_profile(self.store)
        profile.invoice_footer = "Transfer ke BCA 5270001234"
        profile.save()
        self.assertNotIn("Pembayaran ke rekening", self.sheet(self.copies(invoice)["pdf"]))
        profile.invoice_footer = ""
        profile.save()
        services.record_payment(invoice, invoice.total, timezone.localdate(), "cash")
        self.assertNotIn("Pembayaran ke rekening", self.sheet(self.copies(invoice)["pdf"]))

    def test_page_numbers_only_when_there_is_more_than_one_page(self):
        seen = []

        class Document:
            def __init__(self, string, base_url=""):
                self.numbered = "counter(page)" in string

            def render(self):
                self.pages = [1] * pages
                return self

            def write_pdf(self):
                seen.append(self.numbered)
                return b""
        invoice = self.invoice(kabel=1)
        for pages in (1, 2):
            with patch.dict("sys.modules", {"weasyprint": SimpleNamespace(HTML=Document)}):
                invoice_pdf(invoice)
        self.assertEqual(seen, [False, True])
