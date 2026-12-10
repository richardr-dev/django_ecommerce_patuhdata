"""Foreign-currency sales invoices (2026-12-10): booked at the invoice's rate, received at the day's rate with
realised selisih kurs, revalued at month end with the bills and reversed the next day.

Worked example (``apps/tax/foreign_sales.py``): an export invoice of USD 1.000 at 15.500 = Rp15.500.000 (PPN 0%).
USD 400 received at 16.000: bank Rp6.400.000, Piutang down Rp6.200.000, laba kurs Rp200.000. Month end, USD 600 open
at 15.800: Rp9.480.000 vs Rp9.300.000 → laba belum terealisasi Rp180.000, reversed the next day. The rest, USD 600 at
15.000: bank Rp9.000.000, the last Rp9.300.000 cleared, rugi kurs Rp300.000.
"""
import datetime
import uuid
from decimal import Decimal

from django.urls import reverse
from test_sales_docs import Base, balance

from apps.accounting import controls, fx
from apps.accounting.ledger import FX_GAIN, FX_LOSS, RECEIVABLE, VAT, live_entry
from apps.tax import foreign_sales
from apps.tax.models import Invoice
from apps.tax.sales import create_sales_invoice
from apps.tax.services import InvoiceError, record_payment

D = Decimal


class ForeignSalesTests(Base):
    def setUp(self):
        super().setUp()
        self.kabel.stock = 500
        self.kabel.save()
        self.day = self.today - datetime.timedelta(days=20)

    def sell(self, **extra):
        terms = {"currency": "USD", "fx_rate": D(15_500), "is_export": True, **extra}
        return create_sales_invoice(self.store, lines=[{"product": self.kabel, "qty": 100, "unit_price": D(10)}],
            buyer_name="Acme Pte Ltd", customer=self.customer, on_credit=True, issued_on=self.day,
            due_date=self.day + datetime.timedelta(days=30), **terms)

    def test_worked_example(self):
        invoice = self.sell()
        self.assertEqual((invoice.currency, invoice.foreign_total, invoice.total, invoice.tax),
            ("USD", D(1000), D(15_500_000), 0))
        item = invoice.items.get()
        self.assertEqual((item.unit_price, item.foreign_unit_price), (D(155_000), D(10)))
        self.assertEqual(balance(self.store, RECEIVABLE), D(15_500_000))

        first = record_payment(invoice, 0, self.day + datetime.timedelta(days=2), "transfer", user=self.owner,
            bank_account=self.main, foreign_amount=D(400), fx_rate="16.000")
        self.assertEqual((first.amount, first.fx_difference), (D(6_200_000), D(200_000)))
        lines = {l.account.code: (l.debit, l.credit) for l in live_entry(self.store, "invoice_payment", first.pk)
            .lines.select_related("account")}
        self.assertEqual(lines[RECEIVABLE], (0, D(6_200_000)))
        self.assertEqual(lines[FX_GAIN], (0, D(200_000)))
        self.assertEqual(lines[self.main.account.code], (D(6_400_000), 0))
        invoice = Invoice.objects.get(pk=invoice.pk)
        self.assertEqual((foreign_sales.foreign_open(invoice), invoice.amount_due), (D(600), D(9_300_000)))

        month_end = self.day + datetime.timedelta(days=5)
        made = fx.revalue(self.store, month_end, {"USD": D(15_800)}, actor=self.owner)
        self.assertEqual([(r.invoice_id, r.amount) for r in made], [(invoice.pk, D(180_000))])
        self.assertEqual(fx.revalue(self.store, month_end, {"USD": D(15_800)}), [])        # once per day
        self.assertEqual(balance(self.store, RECEIVABLE), D(9_300_000))                      # reversed the next day

        last = record_payment(Invoice.objects.get(pk=invoice.pk), 0, self.day + datetime.timedelta(days=10),
            "transfer", user=self.owner, bank_account=self.main, foreign_amount=D(600), fx_rate=D(15_000))
        self.assertEqual((last.amount, last.fx_difference), (D(9_300_000), D(-300_000)))
        self.assertEqual(balance(self.store, FX_LOSS), D(300_000))
        invoice = Invoice.objects.get(pk=invoice.pk)
        self.assertEqual((invoice.status, invoice.amount_due), (Invoice.STATUS_PAID, 0))
        self.assertEqual(balance(self.store, RECEIVABLE), 0)
        ledger = controls._balances(self.store)
        self.assertEqual(controls.invoice_open_balance(self.store, self.today, ledger).status, controls.OK)
        self.assertEqual(controls.receivable(self.store, self.today, ledger).status, controls.OK)

    def test_a_taxed_domestic_sale_in_usd_books_ppn_in_rupiah(self):
        invoice = self.sell(is_export=False)
        self.assertEqual((invoice.subtotal, invoice.tax, invoice.total), (D(15_500_000), D(1_705_000), D(17_205_000)))
        self.assertEqual(invoice.foreign_total, D(1110))
        self.assertEqual(balance(self.store, VAT), D(1_705_000))

    def test_refusals(self):
        invoice = self.sell()
        with self.assertRaises(InvoiceError):        # more than is owed
            record_payment(invoice, 0, self.today, "transfer", foreign_amount=D(1001), fx_rate=D(16_000))
        with self.assertRaises(InvoiceError):        # PPh withheld on a foreign invoice
            record_payment(invoice, 0, self.today, "transfer", foreign_amount=D(100), fx_rate=D(16_000),
                withheld=D(1000))
        with self.assertRaises(InvoiceError):        # no rate
            self.sell(fx_rate=None)
        with self.assertRaises(InvoiceError):        # prices with PPN in them
            self.sell(prices_include_tax=True)
        from apps.tax.sales import invoice_locks
        self.assertTrue(any("mata uang asing" in r for r in invoice_locks(invoice)))

    def test_the_form_and_the_invoice_page(self):
        self.client.force_login(self.owner)
        url = reverse("merchant-invoice-new")
        self.assertContains(self.client.get(url), "Mata uang invoice")
        self.client.post(url, {"idem": uuid.uuid4().hex, "buyer_name": "Acme", "phone": "-", "address": "Singapore",
            "channel": "manual", "payment_status": "credit", "issued_on": self.today.isoformat(),
            "due_date": (self.today + datetime.timedelta(days=30)).isoformat(),
            "currency": "USD", "fx_rate": "15.500", "is_export": "1",
            "product[]": [str(self.kabel.pk)], "description[]": [""], "qty[]": ["3"], "unit_price[]": ["12.50"],
            "line_discount[]": [""], "unit[]": [""], "note[]": [""], "code[]": [""]})
        invoice = Invoice.objects.filter(store=self.store).order_by("-created_at").first()
        self.assertEqual((invoice.currency, invoice.foreign_total, invoice.total), ("USD", D("37.50"), D(581_250)))
        detail = reverse("merchant-invoice-detail", kwargs={"invoice_id": invoice.pk})
        page = self.client.get(detail)
        self.assertContains(page, "Jumlah diterima (USD)")
        self.client.post(detail, {"action": "pay", "paid_on": self.today.isoformat(), "method": "transfer",
            "bank_account": str(self.main.pk), "foreign_amount": "37,50", "fx_rate": "16.000"})
        invoice = Invoice.objects.get(pk=invoice.pk)
        self.assertEqual(invoice.status, Invoice.STATUS_PAID)
        self.assertEqual(balance(self.store, FX_GAIN), D(18_750))                     # 37,50 x 500
        copy = self.client.get(reverse("merchant-invoice-duplicate", kwargs={"invoice_id": invoice.pk}))
        self.assertEqual(copy.context["initial"]["currency"], "USD")
        self.assertEqual(copy.context["initial"]["lines"][0]["price"], "12.50")
        self.assertContains(self.client.get(reverse("merchant-fx")), "Piutang & utang valas")
