"""A return credits what the buyer paid, after the invoice discount too (2026-12-14, found by putting a day of a PKP
company through the pages: user "product and sales invoice, is it correct already"). Worked example: Sepatu Lari
41 and 42 at 299.000 incl. PPN, 3 × 41 with Rp10.000 line discount + 1 × 42, invoice discount 5.000, ongkir 15.000:
the invoice is 1.196.000. Returning the three 41s credited 886.999 (the line before the invoice discount) and
returning everything 1.185.504, Rp4.504 more than the goods cost the buyer (1.181.000). Now the 41s credit
883.260 and everything 1.180.999,97 (the 0,03 left is Pembulatan 4950 of the inclusive prices)."""
import uuid
from datetime import timedelta
from decimal import Decimal as D

from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone
from test_product_save import row, rows

from apps.accounting.controls import FAIL, WARN, run_checks
from apps.accounting.ledger import post_entry
from apps.catalog.models import Product
from apps.shops.provisioning import install
from apps.tax.credit_notes import line_net
from apps.tax.models import Invoice


class ReturnAfterInvoiceDiscountTests(TestCase):
    def setUp(self):
        done = install(store_name="PT Retur", slug="pt-retur", owner_name="Ana", owner_phone="081299990001",
            is_pkp=True, npwp="0123456789012345", legal_name="PT Retur", address="Jl. A")
        self.store, owner = done["store"], done["owner"]
        self.client = Client()
        self.client.force_login(owner)
        self.today = timezone.localdate()
        post_entry(self.store, date=self.today - timedelta(days=1), memo="Modal",
            amounts={"1100": 10_000_000, "3100": -10_000_000}, source=("test", 1))
        self.client.post("/books/setup/products/new/", {"name": "Sepatu Lari", "price": "", "is_active": "on",
            **rows(row(0, "SL-H41", "Hitam", "41", price="299.000", cost="150.000", stock="10"),
                   row(1, "SL-H42", "Hitam", "42", price="299.000", cost="150.000", stock="5"))})
        self.v41, self.v42 = Product.objects.get(name="Sepatu Lari").variants.order_by("sku")
        self.client.post("/books/sales/invoices/new/", {"idem": uuid.uuid4().hex, "buyer_name": "Budi",
            "phone": "0812", "address": "Jl. B", "channel": "manual", "payment_status": "paid",
            "issued_on": self.today.isoformat(), "prices_include_tax": "1",
            "product[]": [f"v{self.v41.pk}", f"v{self.v42.pk}"], "description[]": ["", ""], "qty[]": ["3", "1"],
            "unit_price[]": ["299.000", "299.000"], "line_discount[]": ["10.000", ""], "unit[]": ["", ""],
            "note[]": ["", ""], "code[]": ["", ""], "lot[]": ["", ""], "discount": "5.000", "shipping": "15.000"})
        self.invoice = Invoice.objects.get(store=self.store)

    def give_back(self, variant, quantity):
        line = self.invoice.order.items.get(variant=variant)
        self.client.post(reverse("merchant-return-create", args=[self.invoice.order.id]), {"order_item": line.pk,
            "request_type": "return_refund", "reason": "defective", "quantity": str(quantity), "received": "1",
            "condition": "good", "refund_method": "credit", "issued_on": self.today.isoformat()})

    def test_the_worked_example(self):
        self.assertEqual(self.invoice.total, D(1196000))
        lines = list(self.invoice.items.all())
        self.assertEqual(sum(line_net(i) for i in lines), self.invoice.subtotal - self.invoice.discount)
        self.give_back(self.v41, 3)
        note = self.invoice.credit_notes.get()
        self.assertEqual(note.total.quantize(D(1)), D(883260))
        self.give_back(self.v42, 1)
        credited = sum(n.total for n in self.invoice.credit_notes.all())
        self.assertEqual(credited, D("1180999.97"))
        self.v41.refresh_from_db()
        self.v42.refresh_from_db()
        self.assertEqual((self.v41.stock, self.v42.stock), (10, 5))
        self.assertEqual([c.key for c in run_checks(self.store, self.today) if c.status in (WARN, FAIL)], [])

    def test_the_credit_note_form_starts_at_what_was_paid(self):
        page = self.client.get(reverse("merchant-credit-note-new") + f"?invoice={self.invoice.pk}")
        self.assertContains(page, 'value="265243" data-price')   # 795.730,22 before PPN / 3, rounded down
