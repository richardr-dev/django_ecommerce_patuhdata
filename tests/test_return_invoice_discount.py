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

    def raise_cost_of_41(self):
        product = self.v41.product
        self.client.post(f"/books/setup/products/{product.pk}/", {"name": "Sepatu Lari", "price": "", "is_active": "on",
            **rows(row(0, "SL-H41", "Hitam", "41", price="299.000", cost="160.000", stock="7", pk=self.v41.pk,
                       product=product.pk),
                   row(1, "SL-H42", "Hitam", "42", price="299.000", cost="150.000", stock="4", pk=self.v42.pk,
                       product=product.pk), initial=2)})
        self.v41.refresh_from_db()
        self.assertEqual((self.v41.cost_price, self.v41.stock), (D(160000), 7))

    def bad_checks(self):
        return [c.key for c in run_checks(self.store, self.today) if c.status in (WARN, FAIL)]

    def test_units_coming_back_after_a_cost_change_join_the_average(self):
        """Sold 3 at 150.000; the cost became 160.000 for the 7 left. A return of the 3 puts 450.000 back in
        Persediaan, so the 10 held are worth 1.570.000 = 157.000 each (before: 10 x 160.000, Rp30.000 above
        the books). Voiding the invoice instead does the same through the reversed HPP."""
        self.raise_cost_of_41()
        self.give_back(self.v41, 3)
        self.v41.refresh_from_db()
        self.assertEqual((self.v41.stock, self.v41.cost_price), (10, D(157000)))
        self.assertEqual(self.bad_checks(), [])

    def test_a_void_after_a_cost_change_keeps_the_books_and_the_shelf_together(self):
        self.raise_cost_of_41()
        self.client.post(f"/books/sales/invoices/{self.invoice.pk}/", {"action": "void", "reason": "salah input"})
        self.invoice.refresh_from_db()
        self.v41.refresh_from_db()
        self.assertEqual((self.invoice.status, self.v41.stock, self.v41.cost_price), ("void", 10, D(157000)))
        self.assertEqual([k for k in self.bad_checks() if k != "voids_after_payment"], [])

    def test_a_receipt_covering_stok_minus_keeps_the_item_card_equal_to_the_shelf(self):
        """42 holds 4 at 150.000; sell 6 (2 short, provisional 150.000), buy 6 at 155.000: 2 cover the minus (HPP
        +10.000 out of Persediaan), 4 stay at 155.000 = 620.000. The item check used to read 630.000 from the card,
        missing the correction."""
        from apps.accounting.cash_purchase import buy_for_cash
        from apps.accounting.inventory_reports import value_by_item
        from apps.accounting.models import Supplier
        self.client.post("/books/sales/invoices/new/", {"idem": uuid.uuid4().hex, "buyer_name": "Dedi",
            "channel": "manual", "payment_status": "credit", "issued_on": self.today.isoformat(),
            "product[]": [f"v{self.v42.pk}"], "description[]": [""], "qty[]": ["6"], "unit_price[]": ["299.000"],
            "line_discount[]": [""], "unit[]": [""], "note[]": [""], "code[]": [""], "lot[]": [""]})
        buy_for_cash(self.store, supplier=Supplier.objects.create(store=self.store, name="Pabrik"),
            lines=[{"sku": "SL-H42", "description": "", "qty": 6, "unit_price": D(155000)}], purchase_date=self.today)
        row = next(r for r in value_by_item(self.store) if r["variant"] == self.v42)
        self.assertEqual((row["units"], row["moved_value"], row["difference"]), (4, D(620000), D(0)))
        self.assertEqual(self.bad_checks(), [])
        from apps.accounting.inventory_reports import stock_card
        card = stock_card(self.store, self.v42.product, variant=self.v42)
        self.assertEqual((card["closing"], card["closing_value"]), (4, D(620000)))
        page = self.client.get("/books/accounting/kartu-stok/?sku=SL-H42")
        self.assertContains(page, "620.000")
        self.assertEqual(self.client.get("/books/accounting/kartu-stok/?sku=SL-H42&format=xlsx").status_code, 200)
