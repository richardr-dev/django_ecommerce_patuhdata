"""Roadmap "Kartu stok & persediaan", phase Now (2026-12-10): every movement carries its cost, the card's value ties to
the ledger per item, and the per-item controls name what is off. Worked example in the first test."""
from decimal import Decimal

from test_sales_docs import Base

from apps.accounting import controls, inventory_reports
from apps.accounting.ledger import post_everything
from apps.accounting.models import Supplier
from apps.accounting.receipts import create_receipt
from apps.orders.models import InventoryMovement
from apps.orders.stock import record_opening_balances
from apps.tax import credit_notes


class ValueByItemTests(Base):
    def setUp(self):
        super().setUp()
        record_opening_balances(self.store)

    def test_receive_sell_return_then_card_item_and_ledger_agree(self):
        # Kabel: 100 on the shelf at Rp60.000 (opening). Receive 20 at Rp66.000 -> average 60.923,08...
        supplier = Supplier.objects.create(store=self.store, name="S")
        create_receipt(self.store, supplier=supplier, received_on=self.today,
            lines=[{"sku": "KBL", "qty": Decimal(20), "unit_cost": Decimal(66_000)}])
        invoice = self.invoice(kabel=10, lampu=0)
        credit_notes.create_credit_note(invoice, lines=self.lines(invoice, qty=2), issued_on=self.today)
        post_everything()
        sale = InventoryMovement.objects.get(store=self.store, kind="commit")
        order_item = invoice.order.items.get(product=self.kabel)
        self.assertIsNotNone(sale.unit_cost)                                    # the sale's movement carries its cost
        self.assertEqual(sale.unit_cost, order_item.unit_cost)                  # and it is the HPP the invoice booked
        card = inventory_reports.stock_card(self.store, self.kabel)
        self.assertEqual(card["closing"], self.on_hand(self.kabel))
        self.assertFalse([r for r in card["rows"] if r["estimated"]])           # no movement is valued by guess
        row = next(r for r in inventory_reports.value_by_item(self.store) if r["product"] == self.kabel)
        self.assertEqual(row["units"], self.on_hand(self.kabel))
        self.assertEqual(row["moved_value"], card["closing_value"])
        self.assertLessEqual(abs(row["difference"]), Decimal(row["units"]) * Decimal("0.005") + 1)
        self.assertFalse([c for c in (controls.inventory_by_item(self.store, self.today, {}),
            controls.sale_cost_tie(self.store, self.today, {})) if c.status == controls.WARN])

    def test_a_movement_without_the_right_cost_is_named(self):
        self.invoice(kabel=3, lampu=0)
        post_everything()
        # The shelf is worth less than the card says: someone changed the product's cost afterwards by hand.
        self.kabel.cost_price = Decimal(90_000)
        self.kabel.save(update_fields=["cost_price"])
        check = controls.inventory_by_item(self.store, self.today, {})
        self.assertEqual(check.status, controls.WARN)
        self.assertTrue(any("KBL" in line for line in check.items))

    def test_opening_stock_typed_before_the_books_carries_the_cost_price(self):
        from apps.accounting import stock_adjustments
        level = self.lampu.inventory_levels.get()
        stock_adjustments.set_quantity(self.store, new_quantity=140, level=level)
        move = InventoryMovement.objects.filter(store=self.store, source_type="setup", inventory_level=level).latest("id")
        self.assertEqual(move.unit_cost, Decimal(30_000))
