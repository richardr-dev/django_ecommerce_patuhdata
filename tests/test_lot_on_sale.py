"""Choosing a lot on a sale.

Worked example (the lots of test_lots: A 30 units expiring in 60 days, B 20 expiring in 10 days): an invoice of 5
with lot A chosen takes A 30 → 25 and leaves B (which FEFO would have drawn) at 20. The invoice line keeps lot A.
A credit note returning 2 puts them back in A. Voiding the invoice returns the other 3 to A, the lot that line
drew. Asking lot B for 25 is refused (B holds 20) and nothing is written; an expired lot cannot be chosen.
"""
from datetime import timedelta
from decimal import Decimal

from test_sales_docs import Base

from apps.accounting.controls import _balances, lots_tie
from apps.accounting.models import Supplier
from apps.accounting.receipts import create_receipt
from apps.catalog.models import InventoryLevel, Product, Warehouse
from apps.orders import lots
from apps.orders.models import StockLot
from apps.orders.stock import record_opening_balances
from apps.tax.credit_notes import create_credit_note
from apps.tax.models import Invoice
from apps.tax.posting import void_invoice
from apps.tax.sales import create_sales_invoice, invoice_lines, update_sales_invoice
from apps.tax.services import InvoiceError

D = Decimal


class LotOnSaleTests(Base):
    def setUp(self):
        super().setUp()
        record_opening_balances(self.store)
        gudang = Warehouse.objects.get(store=self.store)
        self.susu = Product.objects.create(store=self.store, sku="SUSU", name="Susu UHT", slug="susu",
            price=20_000, cost_price=12_000)
        InventoryLevel.objects.create(warehouse=gudang, product=self.susu, on_hand=0)
        lots.start_tracking(self.susu)
        self.susu.refresh_from_db()
        supplier = Supplier.objects.create(store=self.store, name="PT Susu")
        create_receipt(self.store, supplier=supplier, received_on=self.today, number="SJ-77", lines=[
            {"sku": "SUSU", "qty": 30, "unit_cost": D(12_000), "lot": "A", "expiry": self.today + timedelta(days=60)},
            {"sku": "SUSU", "qty": 20, "unit_cost": D(12_000), "lot": "B", "expiry": self.today + timedelta(days=10)}])
        self.a, self.b = (StockLot.objects.get(product=self.susu, code=code) for code in "AB")

    def held(self):
        return {lot.code: lot.quantity for lot in StockLot.objects.filter(product=self.susu)}

    def sell(self, qty, lot):
        return create_sales_invoice(self.store, lines=[{"product": self.susu, "qty": qty, "unit_price": D(20_000),
            "lot": lot}], buyer_name="Budi", customer=self.customer, on_credit=True)

    def test_worked_example(self):
        invoice = self.sell(5, self.a)
        self.assertEqual(self.held(), {"A": 25, "B": 20})
        item = invoice.items.get()
        self.assertEqual(item.lot, self.a)
        create_credit_note(invoice, lines=[{"item": item, "description": item.description, "quantity": 2,
            "unit_price": item.unit_price, "restock": True}], issued_on=self.today)
        self.assertEqual(self.held(), {"A": 27, "B": 20})
        a = StockLot.objects.get(pk=self.a.pk)
        self.assertEqual(a.received_quantity, 30)              # a return is not a receipt
        self.assertEqual(lots_tie(self.store, self.today, _balances(self.store)).status, "ok")

    def test_void_returns_units_to_the_lot_the_line_drew(self):
        invoice = self.sell(5, self.a)
        void_invoice(invoice, actor=self.owner)
        self.assertEqual(self.held(), {"A": 30, "B": 20})
        fefo = create_sales_invoice(self.store, lines=[{"product": self.susu, "qty": 22, "unit_price": D(20_000)}],
            buyer_name="Budi", on_credit=True)                 # no lot chosen: B 20 then A 2
        self.assertEqual(self.held(), {"A": 28, "B": 0})
        void_invoice(fefo, actor=self.owner)
        self.assertEqual(self.held(), {"A": 30, "B": 20})       # each lot gets its own units back

    def test_refusals_write_nothing(self):
        before = Invoice.objects.count()
        with self.assertRaisesMessage(InvoiceError, "Lot B tinggal 20"):
            self.sell(25, self.b)
        self.assertEqual((Invoice.objects.count(), self.held()), (before, {"A": 30, "B": 20}))
        StockLot.objects.filter(pk=self.b.pk).update(expiry_date=self.today - timedelta(days=1))
        self.b.refresh_from_db()
        with self.assertRaisesMessage(InvoiceError, "kedaluwarsa"):
            self.sell(1, self.b)
        other = StockLot.objects.create(store=self.store, product=self.kabel, code="X", received_on=self.today,
            quantity=5)
        with self.assertRaisesMessage(InvoiceError, "bukan milik"):
            self.sell(1, other)

    def test_an_edit_keeps_or_changes_the_lot(self):
        invoice = self.sell(5, self.a)
        lines = invoice_lines(invoice)
        update_sales_invoice(invoice, buyer_name="Budi", issued_on=invoice.issued_on, due_date=invoice.due_date,
            notes="catatan", lines=lines, actor=self.owner)    # nothing changed: the stock stays
        self.assertEqual(self.held(), {"A": 25, "B": 20})
        lines[0]["lot"], lines[0]["qty"] = self.b, D(4)
        update_sales_invoice(invoice, buyer_name="Budi", issued_on=invoice.issued_on, due_date=invoice.due_date,
            notes="", lines=lines, actor=self.owner)
        self.assertEqual(self.held(), {"A": 30, "B": 16})
        self.assertEqual(Invoice.objects.get(pk=invoice.pk).items.get().lot, self.b)


class LotOnTheFormTests(LotOnSaleTests):
    """The invoice form offers the lots still good, soonest expiry first, posts the one chosen as ``lot[]``, and the
    invoice page, PDF, buyer link and surat jalan print it."""
    test_worked_example = test_void_returns_units_to_the_lot_the_line_drew = None
    test_refusals_write_nothing = test_an_edit_keeps_or_changes_the_lot = None

    def post(self, lot):
        import uuid

        from django.test import Client
        client = Client()
        client.force_login(self.owner)
        reply = client.post("/books/sales/invoices/new/", {"idem": uuid.uuid4().hex, "buyer_name": "Budi",
            "phone": "0812", "address": "Jl. A", "channel": "manual", "payment_status": "paid",
            "issued_on": self.today.isoformat(), "product[]": [str(self.susu.pk)], "description[]": [""],
            "qty[]": ["4"], "unit_price[]": ["20000"], "line_discount[]": [""], "unit[]": [""], "note[]": [""],
            "code[]": [""], "lot[]": [lot]})
        return client, reply

    def test_the_form_offers_good_lots_and_saves_the_choice(self):
        from apps.tax.invoice_form_views import _catalog
        entry = next(p for p in _catalog(self.store) if p["id"] == str(self.susu.pk))
        self.assertEqual([lot["id"] for lot in entry["lots"]], [self.b.pk, self.a.pk])   # B expires first
        client, reply = self.post(str(self.a.pk))
        self.assertEqual(reply.status_code, 302)
        invoice = Invoice.objects.filter(store=self.store).latest("id")
        self.assertEqual(invoice.items.get().lot, self.a)
        self.assertEqual(self.held(), {"A": 26, "B": 20})
        from django.urls import reverse
        label = f"Lot A · exp {self.a.expiry_date:%d/%m/%Y}"
        self.assertContains(client.get(reverse("merchant-invoice-detail", args=[invoice.pk])), label)
        edit = client.get(reverse("merchant-invoice-edit", args=[invoice.pk]))
        self.assertEqual(edit.context["initial"]["lines"][0]["lot"], self.a.pk)
        copy = client.get(reverse("merchant-invoice-duplicate", args=[invoice.pk]))
        self.assertEqual(copy.context["initial"]["lines"][0]["lot"], "")   # a copy draws soonest expiry first again

    def test_a_lot_of_another_item_or_unknown_is_refused(self):
        other = Product.objects.create(store=self.store, sku="KEJU", name="Keju", slug="keju", price=1, cost_price=1)
        lots.start_tracking(other)
        foreign = StockLot.objects.create(store=self.store, product=other, code="K1", received_on=self.today)
        for value, text in ((str(foreign.pk), "Lot K1 bukan milik"), ("999999", "Lot yang dipilih tidak ditemukan")):
            _client, reply = self.post(value)
            self.assertEqual(reply.status_code, 200)
            self.assertIn(text, " ".join(str(m) for m in reply.context["messages"]))
        self.assertFalse(Invoice.objects.filter(store=self.store, items__product=self.susu).exists())
        self.assertEqual(self.held(), {"A": 30, "B": 20})
