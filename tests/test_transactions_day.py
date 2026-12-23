"""One day of a retail company, one transaction of every kind, each journal worked out by hand.

A PKP company (PPN 11%) opens with Rp50.000.000 in BCA and 100 Kabel at Rp60.000. ``STEPS`` in the test lists what every
transaction must do to each account (positive is a debit); anything more, less or on another account fails, and the
other journals of the day stay as they were. At the end the stock, the money and every control agree."""
import datetime
import os
from decimal import Decimal

from django.db.models import F, Sum
from django.test import TestCase
from django.utils import timezone

from apps.accounting import bank, controls, inventory, opening, reports, stock_adjustments
from apps.accounting.models import JournalLine, LedgerLock, Supplier
from apps.accounting.payables import create_bill, pay_bill, receive_bill
from apps.catalog.models import InventoryLevel, Product, Warehouse
from apps.orders.stock import stock_audit, transfer_stock
from apps.pos import services as pos
from apps.shops.provisioning import install
from apps.tax import invoice_rules
from apps.tax.credit_notes import create_credit_note, paid_per_unit
from apps.tax.sales import create_sales_invoice
from apps.tax.services import record_payment

D = Decimal


class TransactionsDayTests(TestCase):
    def setUp(self):
        done = install(store_name="Toko Uji", slug="toko-uji", owner_name="Pemilik", owner_phone="081200000002",
            legal_name="PT Toko Uji", npwp="0123456789012345", is_pkp=True)
        self.store, self.owner, self.today = done["store"], done["owner"], timezone.localdate()
        self.gudang = Warehouse.objects.get(store=self.store)
        self.outlet = Warehouse.objects.create(store=self.store, code="KMG", name="Outlet Kemang", is_outlet=True, priority=200)
        self.kabel = Product.objects.create(store=self.store, name="Kabel", slug="kabel", sku="KBL", price=100_000,
            cost_price=60_000)
        stock_adjustments.set_quantity(self.store, new_quantity=100, warehouse=self.gudang, reason="opening",
            level=InventoryLevel.objects.create(product=self.kabel, warehouse=self.gudang), actor=self.owner)
        self.bca = bank.add_bank_account(self.store, name="BCA")
        self.main = next(a for a in bank.bank_accounts(self.store) if a.account.code == "1100")
        self.supplier = Supplier.objects.create(store=self.store, name="PT Pabrik")
        self.names = {self.bca.account.code: "BCA"}
        self.before, self.rows = {}, []

    def totals(self):
        rows = JournalLine.objects.filter(entry__store=self.store).values("account__code").annotate(
            net=Sum(F("debit") - F("credit")))
        return {row["account__code"]: row["net"] for row in rows}

    def step(self, title, action, **expected):
        """``action`` runs and must move exactly the accounts in ``expected`` (``a1400=…``, ``bca=…``)."""
        result, now = action(), self.totals()
        moved = {self.names.get(code, code): now.get(code, D(0)) - self.before.get(code, D(0)) for code in now}
        moved = {code: amount for code, amount in moved.items() if amount}
        self.before = now
        wanted = {key.lstrip("a") if key.startswith("a") else key.upper(): D(str(amount)) for key, amount in expected.items()}
        self.rows.append((title, moved, wanted))
        self.assertEqual(sum(moved.values(), D(0)), D(0), title)
        return result

    def refused(self, title, action):
        before = self.totals()
        with self.assertRaises(ValueError) as caught:
            action()
        self.assertEqual(self.totals(), before, title)
        self.rows.append((title, {"ditolak": str(caught.exception)}, None))

    def on_hand(self, warehouse):
        return InventoryLevel.objects.get(product=self.kabel, warehouse=warehouse).on_hand

    def invoice(self, qty, **kwargs):
        self.kabel.refresh_from_db()
        return create_sales_invoice(self.store, buyer_name="Ibu Sari", issued_on=self.today, actor=self.owner,
            lines=[{"product": self.kabel, "qty": qty, "unit_price": D(100_000)}], **kwargs)

    def test_every_kind_of_transaction(self):
        today, owner, store = self.today, self.owner, self.store
        self.step("Saldo awal", lambda: opening.post_opening(store, date=today - datetime.timedelta(days=1),
            banks={self.bca: D(50_000_000)}, stock=(D(6_000_000), D(0)), actor=owner),
            bca=50_000_000, a1400=6_000_000, a3100=-56_000_000)

        def buy():
            bill = create_bill(store, supplier=self.supplier, bill_date=today, number="PB-1", tax=D(363_000), actor=owner,
                lines=[{"description": "Kabel", "sku": "KBL", "qty": 50, "unit_price": D(66_000)}])
            receive_bill(bill, actor=owner)
            return bill
        bill = self.step("Beli 50 @66.000 + PPN, barang diterima", buy, a1400=3_300_000, a1500=363_000, a2300=-3_663_000)
        self.kabel.refresh_from_db()
        self.assertEqual(self.kabel.cost_price, D(62_000))            # (100 x 60.000 + 50 x 66.000) / 150
        self.step("Bayar tagihan sebagian", lambda: pay_bill(bill, amount=D(2_000_000), paid_on=today,
            bank_account=self.bca, actor=owner), a2300=2_000_000, bca=-2_000_000)
        self.refused("Bayar tagihan lebih dari sisanya", lambda: pay_bill(bill, amount=D(9_000_000), paid_on=today,
            bank_account=self.bca, actor=owner))

        self.step("Jual tunai 2, uang ke BCA", lambda: self.invoice(2, paid_to=self.bca),
            bca=222_000, a4100=-200_000, a2100=-22_000, a5100=124_000, a1400=-124_000)
        credit = self.step("Jual tempo 10, diskon 50.000", lambda: self.invoice(10, on_credit=True, discount=50_000,
            due_date=today + datetime.timedelta(days=30)),
            a1250=1_054_500, a4100=-1_000_000, a4900=50_000, a2100=-104_500, a5100=620_000, a1400=-620_000)
        self.step("Terima pembayaran sebagian", lambda: record_payment(credit, D(500_000), today, "transfer",
            bank_account=self.bca, user=owner), bca=500_000, a1250=-500_000)
        self.refused("Pembayaran lebih dari sisa invoice", lambda: record_payment(credit, D(9_000_000), today, "transfer",
            bank_account=self.bca, user=owner))

        def give_back(restock):
            item = credit.items.get()
            return create_credit_note(credit, issued_on=today, actor=owner, lines=[{"item": item, "description": "Kabel",
                "quantity": 1, "unit_price": paid_per_unit(item), "restock": restock}])
        # The buyer paid 95.000 for one after the discount, plus PPN 10.450.
        self.step("Retur 1, barang baik", lambda: give_back(True),
            a4800=95_000, a2100=10_450, a1250=-105_450, a1400=62_000, a5100=-62_000)
        self.step("Retur 1, barang rusak", lambda: give_back(False), a4800=95_000, a2100=10_450, a1250=-105_450)

        def mistake():
            wrong = self.invoice(5, on_credit=True, due_date=today)
            invoice_rules.void_by_person(wrong, reason="Salah input", actor=owner)
        self.step("Invoice salah lalu dibatalkan", mistake)

        self.step("Bayar sewa", lambda: bank.record_cash_transaction(store, kind="spend", bank_account=self.bca, date=today,
            lines=[("6300", "Sewa", D(1_000_000))], actor=owner), a6300=1_000_000, bca=-1_000_000)
        self.step("2 Kabel rusak di gudang", lambda: stock_adjustments.post_adjustment(store, warehouse=self.gudang,
            adjusted_on=today, reason="damaged", actor=owner, lines=[{"product": self.kabel, "quantity": -2}]),
            a6965=124_000, a1400=-124_000)
        self.step("Kirim 20 ke outlet", lambda: transfer_stock(store=store, product=self.kabel, quantity=20,
            source=self.gudang, target=self.outlet, actor=owner))

        register = pos.create_register(store, outlet=self.outlet, code="K1", actor=owner)
        self.names[register.cash_account.account.code] = "LACI"
        shift = self.step("Buka shift, modal 500.000", lambda: pos.open_shift(register, opening_float=D(500_000),
            actor=owner, fund_from=self.bca), laci=500_000, bca=-500_000)

        def ring(key, qty, **tender):
            self.kabel.refresh_from_db()
            return pos.sell(register, cashier=owner, idem_key=key, lines=[{"product": self.kabel, "qty": qty}], tenders=[tender])
        # Shelf price 100.000 holds PPN 9.909; 90.090,09 + 9.909 leaves 0,91 for Pembulatan.
        one = {"a4100": "-90090.09", "a4950": "-0.91", "a2100": -9_909, "a5100": 62_000, "a1400": -62_000}
        sale = self.step("Kasir: 1 tunai, dibayar 150.000", lambda: ring("a", 1, method="cash", amount=150_000), laci=100_000, **one)
        self.assertEqual(sale.change, D(50_000))
        self.step("Struk yang sama terkirim lagi", lambda: ring("a", 1, method="cash", amount=150_000))
        self.step("Kasir: 1 lewat QRIS", lambda: ring("b", 1, method="qris", amount=100_000), a1210=100_000, **one)
        self.step("Kasir: struk salah lalu dibatalkan", lambda: pos.void_sale(ring("c", 3, method="cash", amount=300_000),
            actor=owner, reason="Salah barang"))
        self.step("Kasir: retur 1, uang dari laci", lambda: pos.refund_sale(sale, actor=owner, reason="Tidak cocok",
            lines=[{"item": sale.invoice.items.get().pk, "quantity": 1, "restock": True}]),
            laci=-100_000, a4800=90_091, a2100=9_909, a1400=62_000, a5100=-62_000)
        self.step("Tutup shift: kurang 5.000, sisanya disetor", lambda: pos.close_shift(shift, counted_cash=D(495_000),
            actor=owner, deposit_to=self.bca), a6980=5_000, bca=495_000, laci=-500_000)

        LedgerLock.objects.create(store=store, locked_through=today - datetime.timedelta(days=1))
        self.refused("Biaya di bulan yang sudah ditutup", lambda: bank.record_cash_transaction(store, kind="spend",
            bank_account=self.bca, date=today - datetime.timedelta(days=1), lines=[("6300", "Sewa", D(1))], actor=owner))

        self.show()
        self.assertEqual([(title, moved) for title, moved, wanted in self.rows if wanted is not None and moved != wanted], [])
        # 150 bought - 2 - 10 + 1 back - 2 damaged = 137, of which 20 went to the outlet and 1 was sold there.
        self.assertEqual((self.on_hand(self.gudang), self.on_hand(self.outlet)), (117, 19))
        self.assertEqual(self.before["1400"], D(136 * 62_000))
        self.assertEqual((stock_audit(store), inventory.reconciliation(store)["difference"]), ([], D(0)))
        credit.refresh_from_db()
        self.assertEqual((credit.amount_due, self.before["1250"]), (D(343_600), D(343_600)))
        self.assertTrue(reports.balance_sheet(store, today)["balanced"])
        bad = {c.key: c.summary for c in controls.run_checks(store, today) if c.status in (controls.FAIL, controls.ERROR, controls.WARN)}
        self.assertEqual(bad, {})

    def show(self):
        if os.environ.get("SHOW_TRANSACTIONS"):
            for title, moved, wanted in self.rows:
                print("OK " if wanted in (None, moved) else "BEDA", title, "|", ", ".join(f"{k} {v:+,.2f}" if isinstance(v, D) else str(v)
                    for k, v in moved.items()) or "tidak ada perubahan")
