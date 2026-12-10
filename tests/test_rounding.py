"""Rounding, pinned: every amount is rounded half up to the cent, and the cents moving-average costing leaves in
Persediaan are booked away each month (``accounting/inventory_rounding.py``).

Worked example: 3 units at 10,00 and 7 at 10,01 average 10,007 → 10,01. Selling the 10 books HPP 100,10 while the
goods cost 100,07, so Persediaan holds −0,03 with nothing on the shelf. The month's true-up books 0,03 back from HPP.
"""
import ast
import datetime
import io
from decimal import Decimal

from django.core.management import call_command
from test_architecture import ROOT
from test_sales_docs import Base

from apps.accounting import inventory_rounding
from apps.accounting.ledger import COGS, INVENTORY, account_balances
from apps.accounting.models import JournalEntry, Supplier
from apps.accounting.receipts import create_receipt
from apps.catalog.models import InventoryLevel
from apps.tax.sales import create_sales_invoice

D = Decimal


def balances(store):
    return {a.code: a.balance for a in account_balances(store)}


class InventoryRoundingTests(Base):
    def setUp(self):
        super().setUp()
        InventoryLevel.objects.filter(product__store=self.store).update(on_hand=0)   # start with empty shelves
        self.kabel.cost_price = 0
        self.kabel.save(update_fields=["cost_price"])
        self.supplier = Supplier.objects.create(store=self.store, name="PT Kabel")

    def receive(self, qty, cost):
        create_receipt(self.store, supplier=self.supplier, received_on=self.today, actor=self.owner,
            lines=[{"sku": "KBL", "qty": D(qty), "unit_cost": D(cost)}])

    def sell_all(self):
        create_sales_invoice(self.store, buyer_name="Budi", on_credit=True, actor=self.owner,
            lines=[{"product": self.kabel, "qty": 10, "unit_price": D(20)}])

    def test_the_worked_example(self):
        self.receive(3, "10.00")
        self.receive(7, "10.01")
        self.kabel.refresh_from_db()
        self.assertEqual(self.kabel.cost_price, D("10.01"))             # 10,007 rounded half up
        self.sell_all()
        self.assertEqual(balances(self.store)[INVENTORY], D("-0.03"))
        self.assertEqual(inventory_rounding.difference(self.store), D("-0.03"))
        entry = inventory_rounding.true_up(self.store, self.today)
        self.assertEqual(balances(self.store)[INVENTORY], D(0))
        self.assertEqual(balances(self.store)[COGS], D("100.07"))      # what the goods really cost
        self.assertEqual(entry.source_type, "inventory_rounding")
        self.assertIsNone(inventory_rounding.true_up(self.store, self.today))   # once per month

    def test_a_real_difference_is_never_booked_away(self):
        self.receive(10, "10.00")
        InventoryLevel.objects.filter(product=self.kabel).update(on_hand=9)   # a unit gone without a document
        self.assertEqual(inventory_rounding.difference(self.store), D(10))
        self.assertIsNone(inventory_rounding.true_up(self.store, self.today))

    def test_run_books_trues_up_last_month(self):
        self.receive(3, "10.00")
        self.receive(7, "10.01")
        self.sell_all()
        call_command("run_books", stdout=io.StringIO())
        last_month_end = self.today.replace(day=1) - datetime.timedelta(days=1)
        key = inventory_rounding.month_key(last_month_end)
        self.assertTrue(JournalEntry.objects.filter(store=self.store, source_type="inventory_rounding",
            source_id=key).exists())
        self.assertEqual(balances(self.store)[INVENTORY], D(0))


class HalfUpEverywhereTests(Base):
    def test_every_quantize_names_its_rounding(self):
        """Python's default is banker's rounding (0,125 → 0,12); accounting rounds half up (→ 0,13)."""
        bare = []
        for path in sorted((ROOT / "apps").rglob("*.py")):
            if "migrations" in path.parts:
                continue
            for node in ast.walk(ast.parse(path.read_text())):
                if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                        and node.func.attr == "quantize" and len(node.args) < 2
                        and not any(k.arg == "rounding" for k in node.keywords)):
                    bare.append(f"{path.relative_to(ROOT)}:{node.lineno}")
        self.assertEqual(bare, [])


class InvoiceRoundingTests(Base):
    """Money on invoices (2026-12-10, user: "money matters, number 1 priority"). Worked example: a sheet sells 3 Kabel
    for Rp100.000. Dividing gave 33.333,33 a unit and a line of 99.999,99; now the price is 33.334 and Rp2 comes off
    as the line's discount, so the line is exactly 100.000 in whole rupiah. Returning all 3 credits exactly 100.000
    (+ PPN), leaving nothing owed; before, the per-unit credit (rounded down) left Rp0,01 open forever."""

    def test_a_line_is_rounded_once_half_up(self):
        from apps.tax.sales import line_net
        self.assertEqual(line_net({"qty": D("1.5"), "unit_price": D("33333.33")}), D("50000.00"))   # 49.999,995
        self.assertEqual(line_net({"qty": 3, "unit_price": D("0.125")}), D("0.38"))
        invoice = create_sales_invoice(self.store, buyer_name="Budi", on_credit=True, actor=self.owner,
            lines=[{"description": "Jasa pasang (jam)", "qty": D("1.5"), "unit_price": D("33333.33")},
                   {"description": "Jasa kirim (kg)", "qty": D("2.5"), "unit_price": D("10000.01")}])
        items = list(invoice.items.all())
        self.assertEqual(sum(i.line_total for i in items), invoice.subtotal)   # printed lines add up
        self.assertEqual(invoice.subtotal, D("75000.03"))   # 50.000,00 + 25.000,03 (25.000,025 half up)

    def test_whole_price_keeps_the_line_total(self):
        from apps.tax.sheet_import import whole_price
        self.assertEqual(whole_price(100000, 3), (D(33334), D(2)))
        self.assertEqual(whole_price(90000, 3), (D(30000), D(0)))
        self.assertEqual(whole_price(10001, 2), (D(5001), D(1)))

    def test_a_sheet_line_is_the_files_amount_in_whole_rupiah_and_a_full_return_clears_it(self):
        from test_sheet_imports import xlsx

        from apps.tax import invoice_batch as batch
        from apps.tax import sheet_import
        from apps.tax.credit_notes import create_credit_note
        from apps.tax.invoice_drafts import unit_credit
        head = ["Date", "No. Pesanan", "SKU", "Qty", "Customer Name", "Sales Channel", "Status", "Sales", "Ongkir"]
        text, _notes = sheet_import.invoice_rows(self.store, xlsx([head,
            [self.today.strftime("%d/%m/%Y"), "ORD-R1", "KBL", 3, "Budi", "Langsung", "Penjualan", 100000, ""]]))
        invoice, = batch.create_all(self.store, batch.parse_paste(self.store, text), actor=self.owner)
        item = invoice.items.get()
        self.assertEqual((item.quantity, item.unit_price, item.discount, item.line_total),
                         (D(3), D(33334), D(2), D(100000)))
        self.assertEqual((invoice.subtotal, invoice.tax, invoice.total), (D(100000), D(11000), D(111000)))
        create_credit_note(invoice, issued_on=self.today, actor=self.owner,
            lines=[{"item": item, "quantity": 1, "unit_price": unit_credit(item), "restock": True}])
        note = create_credit_note(invoice, issued_on=self.today, actor=self.owner,
            lines=[{"item": item, "quantity": 2, "unit_price": unit_credit(item), "restock": True}])
        self.assertEqual(note.items.get().line_total, D("66666.67"))   # 33.333,33 + 66.666,67 = 100.000
        invoice.refresh_from_db()
        self.assertEqual(invoice.amount_due, D(0))

    def test_a_price_chosen_on_purpose_is_credited_as_typed(self):
        from apps.tax.credit_notes import create_credit_note
        invoice = create_sales_invoice(self.store, buyer_name="Budi", on_credit=True, actor=self.owner,
            lines=[{"product": self.kabel, "qty": 2, "unit_price": D(100000)}])
        note = create_credit_note(invoice, issued_on=self.today, actor=self.owner,
            lines=[{"item": invoice.items.get(), "quantity": 2, "unit_price": D(90000), "restock": True}])
        self.assertEqual(note.subtotal, D(180000))


class PpnRoundingTests(Base):
    """PPN keluaran in whole rupiah, rounded down (user decision 2026-12-10). Worked example: DPP 12.345 at 11% =
    1.357,95 → PPN 1.357, total 13.702, the figure the invoice prints and Piutang holds. Before, the books held
    13.702,95 while every document printed 13.703. Returned in three parts, the notes' PPN adds up to the invoice's
    exactly: the last note takes what is left instead of rounding down again."""

    def test_vat_is_whole_rupiah_rounded_down(self):
        from apps.tax.services import vat_amount
        self.assertEqual(vat_amount(D(12345), D(11)), D(1357))
        self.assertEqual(vat_amount(D(100000), D(11)), D(11000))
        self.assertEqual(vat_amount(D("999.99"), D(11)), D(109))
        self.assertEqual(vat_amount(D(0), D(11)), D(0))

    def test_the_invoice_prints_what_it_books(self):
        from apps.accounting.ledger import live_entry
        from apps.shops.currency import current
        invoice = create_sales_invoice(self.store, buyer_name="Budi", on_credit=True, actor=self.owner,
            lines=[{"description": "Jasa", "qty": 1, "unit_price": D(12345)}])
        self.assertEqual((invoice.tax, invoice.total), (D(1357), D(13702)))
        entry = live_entry(self.store, "invoice", invoice.pk)
        receivable = sum(line.debit for line in entry.lines.all() if line.account.code == "1250")
        self.assertEqual(receivable, D(13702))
        self.assertEqual(current().format(invoice.total), "Rp13.702")

    def test_returns_in_parts_credit_exactly_the_invoices_ppn(self):
        from apps.tax.credit_notes import create_credit_note
        from apps.tax.invoice_drafts import unit_credit
        invoice = create_sales_invoice(self.store, buyer_name="Budi", on_credit=True, actor=self.owner,
            lines=[{"product": self.kabel, "qty": 3, "unit_price": D(33335)}])
        self.assertEqual((invoice.subtotal, invoice.tax), (D(100005), D(11000)))   # 11.000,55 rounded down
        item = invoice.items.get()
        notes = [create_credit_note(invoice, issued_on=self.today, actor=self.owner,
            lines=[{"item": item, "quantity": 1, "unit_price": unit_credit(item), "restock": True}]) for _ in range(3)]
        self.assertEqual([n.tax for n in notes], [D(3666), D(3666), D(3668)])
        self.assertEqual(sum(n.total for n in notes), invoice.total)
        invoice.refresh_from_db()
        self.assertEqual(invoice.amount_due, D(0))
