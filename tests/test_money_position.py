"""Posisi uang: where the company's money is today.

Worked example: Rp5.000.000 put in the main bank; Rp1.000.000 moved to the Shopee shop's seller wallet and
Rp200.000 to the outlet's cash drawer (bank left 3.800.000, in hand 4.000.000). Budi owes Rp222.000 not yet due and
Rp111.000 ten days late; a marketplace sale of Rp500.000 waits in Piutang marketplace without a payout record; a
supplier bill of Rp600.000 is due in 3 days. Soon = 4.000.000 + 1.000.000 + 500.000 = 5.500.000; net = 5.500.000
+ 333.000 − 600.000 = 5.233.000.
"""
import datetime
from decimal import Decimal

from django.urls import reverse
from test_sales_docs import Base

from apps.accounting import bank, money_position
from apps.accounting.ledger import post_entry
from apps.accounting.models import Supplier
from apps.accounting.payables import create_bill
from apps.catalog.models import Warehouse
from apps.channels import wallet
from apps.channels.models import SalesChannel
from apps.pos import services as pos

D = Decimal


class MoneyPositionTests(Base):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.owner)
        bank.record_cash_transaction(self.store, kind="receive", bank_account=self.main, date=self.today,
            lines=[("3100", "Setoran modal", D(5_000_000))])
        shop = SalesChannel.objects.create(store=self.store, platform="shopee", name="Kopi Official")
        self.wallet = wallet.ensure_wallet(shop)
        outlet = Warehouse.objects.create(store=self.store, code="KMG", name="Outlet Kemang", is_outlet=True)
        self.register = pos.create_register(self.store, outlet=outlet, code="K1")
        for target, amount in ((self.wallet, 1_000_000), (self.register.cash_account, 200_000)):
            bank.record_cash_transaction(self.store, kind="transfer", bank_account=self.main, date=self.today,
                to_bank_account=target, amount=D(amount))
        self.invoice(kabel=2, due_days=10)
        self.invoice(kabel=1, days_ago=40, due_days=30)
        post_entry(self.store, date=self.today, memo="Penjualan marketplace", amounts={"1300": D(500_000),
            "4100": D(-500_000)}, source=("test_mp", 1))
        supplier = Supplier.objects.create(store=self.store, name="Pabrik")
        create_bill(self.store, supplier=supplier, number="B-1", lines=[{"description": "Barang", "qty": 1,
            "unit_price": D(600_000)}], bill_date=self.today, due_date=self.today + datetime.timedelta(days=3),
            category="6900")

    def test_worked_example(self):
        m = money_position.build(self.store, self.today)
        self.assertEqual(m["ready"].total, D(3_800_000))
        self.assertEqual(m["drawers"].total, D(200_000))
        self.assertEqual(m["wallets"].total, D(1_000_000))
        self.assertIn("Shopee · Kopi Official", m["wallets"].rows[0].note)
        self.assertEqual(m["in_hand"], D(4_000_000))
        self.assertEqual(m["held"].total, D(500_000))
        self.assertEqual([r.name for r in m["held"].rows], ["Belum terinci"])   # no payout record behind it
        self.assertEqual(m["receivable"].total, D(333_000))
        self.assertEqual(m["overdue"], D(111_000))
        self.assertEqual(m["payable"].total, D(600_000))
        self.assertEqual(m["due_soon"], D(600_000))
        self.assertEqual(m["soon"], D(5_500_000))
        self.assertEqual(m["net"], D(5_233_000))

    def test_the_page(self):
        page = self.client.get(reverse("merchant-money-position"))
        self.assertContains(page, "Posisi uang")
        self.assertContains(page, "Saldo penjual marketplace")
        self.assertContains(page, "Laci kasir")
        self.assertContains(page, "Outlet Kemang")
        self.assertContains(page, "Tertahan di marketplace")
