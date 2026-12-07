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
