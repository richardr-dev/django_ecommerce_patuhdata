"""Uang muka pembelian: a down payment to a supplier, used on its bill, the rest paid back."""
from datetime import timedelta
from decimal import Decimal

from django.contrib.auth.models import User
from django.urls import reverse
from test_sales_docs import Base

from apps.accounting import approvals, controls, supplier_advances
from apps.accounting.ledger import (
    PAYABLE,
    SUPPLIER_ADVANCE,
    LedgerError,
    account_balances,
    post_journal,
)
from apps.accounting.models import ApprovalPolicy, ApprovalRequest, Bill, Supplier, SupplierAdvance
from apps.accounting.payables import PayableError, create_bill, pay_bill
from apps.accounting.purchasing import create_po
from apps.shops.models import StoreStaff


def balances(store):
    return {a.code: a.balance for a in account_balances(store)}


class AdvanceBase(Base):
    def setUp(self):
        super().setUp()
        self.supplier = Supplier.objects.create(store=self.store, name="PT Kain")
        self.bank_code = self.main.account.code
        self.before = balances(self.store)

    def delta(self, code):
        return balances(self.store).get(code, 0) - self.before.get(code, 0)

    def bill(self, qty=50):
        return create_bill(self.store, supplier=self.supplier, bill_date=self.today, actor=self.owner,
            due_date=self.today + timedelta(days=30), tax=Decimal(qty * 11_000),
            lines=[{"description": "Kabel", "qty": Decimal(qty), "unit_price": Decimal(100_000), "sku": "KBL"}])

    def advance(self, amount=3_000_000, **extra):
        return supplier_advances.pay(self.store, supplier=self.supplier, amount=Decimal(amount), paid_on=self.today,
            bank_account=self.main, actor=self.owner, **extra)


class WorkedExampleTests(AdvanceBase):
    def test_dp_on_an_order_then_the_bill_then_the_rest_paid_back(self):
        po = create_po(self.store, supplier=self.supplier, order_date=self.today, actor=self.owner,
            lines=[{"sku": "KBL", "qty": 50, "unit_cost": Decimal(100_000)}])
        dp = self.advance(3_000_000, purchase_order=po, reference="TRF-01")
        self.assertEqual(dp.number, f"UMP/{self.today:%Y}/0001")
        self.assertEqual(self.delta(SUPPLIER_ADVANCE), Decimal(3_000_000))       # an asset, not a cost
        self.assertEqual(self.delta(self.bank_code), Decimal(-3_000_000))

        bill = self.bill()                                                       # 5.000.000 + PPN 550.000
        self.assertEqual(bill.total, Decimal(5_550_000))
        payment = supplier_advances.apply(bill, dp, Decimal(3_000_000), on=self.today, actor=self.owner)
        bill.refresh_from_db()
        self.assertEqual((bill.amount_due, bill.status), (Decimal(2_550_000), Bill.STATUS_PARTIAL))
        self.assertEqual((payment.method, payment.advance), ("advance", dp))
        self.assertEqual(self.delta(SUPPLIER_ADVANCE), 0)
        self.assertEqual(self.delta(self.bank_code), Decimal(-3_000_000))        # no money moved for the use
        pay_bill(bill, amount=Decimal(2_550_000), paid_on=self.today, actor=self.owner, bank_account=self.main)
        bill.refresh_from_db()
        self.assertEqual(bill.status, Bill.STATUS_PAID)
        self.assertEqual(self.delta(PAYABLE), 0)
        dp.refresh_from_db()
        self.assertEqual((dp.used, dp.remaining), (Decimal(3_000_000), 0))

        extra = self.advance(1_000_000, note="DP warna yang batal")
        supplier_advances.refund(extra, Decimal(1_000_000), received_on=self.today, bank_account=self.main,
            actor=self.owner)
        self.assertEqual(extra.number, f"UMP/{self.today:%Y}/0002")
        self.assertEqual(self.delta(SUPPLIER_ADVANCE), 0)
        self.assertEqual(self.delta(self.bank_code), Decimal(-5_550_000))         # only the goods were paid for
        self.assertEqual(supplier_advances.open_total(self.store), 0)
        check = next(c for c in controls.run_checks(self.store, self.today) if c.key == "supplier_advance")
        self.assertEqual(check.status, controls.OK)


class GuardTests(AdvanceBase):
    def test_what_is_refused(self):
        dp = self.advance(1_000_000)
        bill = self.bill(qty=5)                                                   # 555.000
        with self.assertRaises(supplier_advances.AdvanceError):
            supplier_advances.apply(bill, dp, Decimal(600_000), on=self.today)     # more than the bill
        with self.assertRaises(supplier_advances.AdvanceError):
            supplier_advances.apply(bill, dp, Decimal(100), on=self.today - timedelta(days=1))  # before the DP
        other = Supplier.objects.create(store=self.store, name="CV Lain")
        other_bill = create_bill(self.store, supplier=other, bill_date=self.today, lines=[{"description": "Jasa",
            "qty": Decimal(1), "unit_price": Decimal(100_000)}])
        with self.assertRaises(supplier_advances.AdvanceError):
            supplier_advances.apply(other_bill, dp, Decimal(100_000), on=self.today)  # someone else's bill
        supplier_advances.apply(bill, dp, Decimal(555_000), on=self.today)
        second = self.bill(qty=10)
        with self.assertRaises(supplier_advances.AdvanceError):
            supplier_advances.apply(second, dp, Decimal(500_000), on=self.today)   # only 445.000 left
        with self.assertRaises(supplier_advances.AdvanceError):
            supplier_advances.refund(dp, Decimal(500_000), received_on=self.today)
        with self.assertRaises(supplier_advances.AdvanceError):
            supplier_advances.void(dp, reason="salah catat")                     # already used
        with self.assertRaises(supplier_advances.AdvanceError):
            supplier_advances.pay(self.store, supplier=self.supplier, amount=Decimal(1),
                paid_on=self.today + timedelta(days=1))                         # future
        with self.assertRaises(PayableError):
            pay_bill(second, amount=Decimal(1), paid_on=self.today, method="advance")
        with self.assertRaises(LedgerError):                                      # 1350 is a control account
            post_journal(self.store, date=self.today, memo="x", lines=[(SUPPLIER_ADVANCE, Decimal(10), 0),
                ("3100", 0, Decimal(10))])

    def test_undo_the_use_and_void_an_unused_one(self):
        dp = self.advance(1_000_000)
        bill = self.bill(qty=5)
        payment = supplier_advances.apply(bill, dp, Decimal(555_000), on=self.today)
        with self.assertRaises(supplier_advances.AdvanceError):
            supplier_advances.unapply(payment, reason="x")                        # a reason is needed
        supplier_advances.unapply(payment, reason="salah tagihan")
        bill.refresh_from_db()
        dp.refresh_from_db()
        self.assertEqual((bill.amount_due, bill.status, dp.remaining),
            (Decimal(555_000), Bill.STATUS_OPEN, Decimal(1_000_000)))
        supplier_advances.void(dp, reason="jumlah salah ketik", actor=self.owner)
        dp.refresh_from_db()
        self.assertTrue(dp.is_void)
        self.assertEqual(dp.remaining, 0)
        self.assertEqual(self.delta(SUPPLIER_ADVANCE), 0)
        self.assertEqual(self.delta(self.bank_code), 0)
        self.assertEqual(self.delta(PAYABLE), Decimal(555_000))         # the bill is owed again
        with self.assertRaises(supplier_advances.AdvanceError):
            supplier_advances.apply(bill, dp, Decimal(1), on=self.today)


class PageTests(AdvanceBase):
    def test_pay_use_and_refund_through_the_pages(self):
        self.client.force_login(self.owner)
        url = reverse("merchant-supplier-advances")
        page = self.client.get(url, {"supplier": self.supplier.pk, "buka": "adv-dialog"})
        self.assertContains(page, "Bayar uang muka ke supplier")
        post = {"idem": "k1", "supplier": self.supplier.pk, "amount": "2.000.000", "paid_on": self.today.isoformat(),
            "bank_account": self.main.pk, "method": "transfer", "note": "DP kain"}
        response = self.client.post(url, post)
        dp = SupplierAdvance.objects.get()
        self.assertRedirects(response, reverse("merchant-supplier-advance", args=[dp.pk]))
        self.client.post(url, post)                                               # a double submit
        self.assertEqual(SupplierAdvance.objects.count(), 1)
        self.assertEqual(dp.amount, Decimal(2_000_000))

        bill = self.bill(qty=10)                                                  # 1.110.000
        detail = self.client.get(reverse("merchant-bill-detail", args=[bill.pk]))
        self.assertContains(detail, "Pakai uang muka")
        self.assertNotContains(detail, '<option value="advance">')                # not a method of Bayar tagihan
        self.client.post(reverse("merchant-bill-detail", args=[bill.pk]), {"action": "apply_advance", "idem": "a1",
            "advance": dp.pk, "amount": "1.110.000", "on": self.today.isoformat()})
        bill.refresh_from_db()
        self.assertEqual(bill.status, Bill.STATUS_PAID)
        detail = self.client.get(reverse("merchant-bill-detail", args=[bill.pk]))
        self.assertContains(detail, dp.number)
        self.assertContains(detail, "Batalkan pemakaian")

        page = self.client.get(reverse("merchant-supplier-advance", args=[dp.pk]))
        self.assertContains(page, "Supplier mengembalikan")
        self.client.post(reverse("merchant-supplier-advance", args=[dp.pk]), {"action": "refund", "idem": "r1",
            "amount": "890.000", "received_on": self.today.isoformat(), "bank_account": self.main.pk})
        dp.refresh_from_db()
        self.assertEqual(dp.remaining, 0)
        self.assertContains(self.client.get(url, {"status": "habis"}), dp.number)
        self.assertContains(self.client.get(reverse("merchant-supplier-detail", args=[self.supplier.pk])),
            "Bayar uang muka")

    def test_a_large_dp_waits_for_another_approver(self):
        finance = User.objects.create_user("adv-fin", password="x")
        StoreStaff.objects.create(store=self.store, user=finance, role="finance")
        ApprovalPolicy.objects.create(store=self.store, kind="bill_payment", threshold=Decimal(1_000_000),
            enabled=True)
        self.client.force_login(self.owner)
        self.client.post(reverse("merchant-supplier-advances"), {"idem": "k2", "supplier": self.supplier.pk,
            "amount": "5.000.000", "paid_on": self.today.isoformat(), "bank_account": self.main.pk})
        self.assertFalse(SupplierAdvance.objects.exists())
        request = ApprovalRequest.objects.get()
        approvals.approve(request, finance)
        dp = SupplierAdvance.objects.get()
        self.assertEqual((dp.amount, dp.created_by), (Decimal(5_000_000), self.owner))
        self.assertEqual(self.delta(SUPPLIER_ADVANCE), Decimal(5_000_000))


class CreditFromDebitNoteTests(AdvanceBase):
    """Goods returned on a bill already paid: the part above what is owed is a credit with the supplier."""

    def test_return_on_a_paid_bill_becomes_a_credit_used_on_the_next_bill(self):
        from apps.accounting import supplier_notes
        from apps.accounting.ledger import INVENTORY
        from apps.accounting.payables import receive_bill
        bill = self.bill(qty=10)                                                  # 1.000.000 + PPN 110.000
        receive_bill(bill, actor=self.owner)
        pay_bill(bill, amount=Decimal(1_110_000), paid_on=self.today, actor=self.owner, bank_account=self.main)
        item = bill.items.get()
        note = supplier_notes.create_debit_note(bill, quantities={item.pk: 4}, reason="cacat", note_date=self.today,
            actor=self.owner)
        self.assertEqual((note.total, note.credit_amount), (Decimal(444_000), Decimal(444_000)))
        bill.refresh_from_db()
        self.assertEqual((bill.amount_due, bill.status), (0, Bill.STATUS_PAID))       # never negative
        credit = note.supplier_credit
        self.assertEqual((credit.amount, credit.remaining, credit.supplier), (Decimal(444_000), Decimal(444_000),
            self.supplier))
        self.assertEqual(self.delta(PAYABLE), 0)
        self.assertEqual(self.delta(SUPPLIER_ADVANCE), Decimal(444_000))              # the supplier owes us
        self.assertEqual(self.delta(INVENTORY), Decimal(600_000))                     # 10 in, 4 back at 100.000
        check = next(c for c in controls.run_checks(self.store, self.today) if c.key == "supplier_advance")
        self.assertEqual(check.status, controls.OK)
        with self.assertRaises(supplier_advances.AdvanceError):
            supplier_advances.void(credit, reason="tidak jadi")                       # void the note instead

        nxt = self.bill(qty=5)                                                    # 555.000
        supplier_advances.apply(nxt, credit, Decimal(444_000), on=self.today)
        nxt.refresh_from_db()
        self.assertEqual(nxt.amount_due, Decimal(111_000))
        with self.assertRaises(supplier_notes.NoteError):
            supplier_notes.void_debit_note(note, reason="salah")                      # its credit was used
        self.assertEqual(self.delta(SUPPLIER_ADVANCE), 0)

    def test_part_owed_part_credit_and_void_puts_it_back(self):
        from apps.accounting import supplier_notes
        from apps.accounting.payables import receive_bill
        bill = self.bill(qty=10)
        receive_bill(bill, actor=self.owner)
        pay_bill(bill, amount=Decimal(1_000_000), paid_on=self.today, actor=self.owner, bank_account=self.main)
        note = supplier_notes.create_debit_note(bill, quantities={bill.items.get().pk: 2}, reason="cacat",
            note_date=self.today)
        self.assertEqual((note.total, note.credit_amount), (Decimal(222_000), Decimal(112_000)))  # 110.000 was owed
        bill.refresh_from_db()
        self.assertEqual(bill.amount_due, 0)
        supplier_notes.void_debit_note(note, reason="salah ketik jumlah")
        note.supplier_credit.refresh_from_db()
        self.assertTrue(note.supplier_credit.is_void)
        bill.refresh_from_db()
        self.assertEqual(bill.amount_due, Decimal(110_000))
        self.assertEqual(self.delta(SUPPLIER_ADVANCE), 0)
        self.client.force_login(self.owner)
        self.assertContains(self.client.get(reverse("merchant-bill-detail", args=[bill.pk])), "Retur ke supplier")
