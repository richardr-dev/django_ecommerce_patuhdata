"""A supplier payment recorded by mistake can be undone (it could not until 2026-12-29)."""
from decimal import Decimal

from django.contrib.auth.models import User
from django.urls import reverse
from test_giro import GiroBase

from apps.accounting import controls
from apps.accounting.ledger import PAYABLE, account_balances
from apps.accounting.models import (
    Bill,
    BillPayment,
    JournalLine,
    LedgerLock,
    Withholding,
    WithholdingDeposit,
)
from apps.accounting.payables import PayableError, pay_bill, void_bill, void_payment
from apps.shops.models import AuditLog, StoreStaff
from apps.tax import giro
from apps.tax.models import Giro

D = Decimal


class VoidBillPaymentTests(GiroBase):
    def pay(self, bill, amount, **extra):
        return pay_bill(bill, amount=D(amount), paid_on=self.today, actor=self.owner, bank_account=self.main, **extra)

    def undo(self, payment, reason="salah tagihan"):
        return void_payment(payment, reason=reason, actor=self.owner)

    def test_worked_example_paid_twice_by_mistake(self):
        bill = self.bill(qty=10)                                               # 1.110.000
        first, second = self.pay(bill, 610_000), self.pay(bill, 500_000)
        self.assertEqual((self.delta(self.bank_code), self.delta(PAYABLE)), (D(-1_110_000), 0))
        bill = self.undo(second)
        self.assertEqual((bill.status, bill.amount_due), (Bill.STATUS_PARTIAL, D(500_000)))
        self.assertEqual((self.delta(self.bank_code), self.delta(PAYABLE)), (D(-610_000), D(500_000)))
        bill = self.undo(first)
        self.assertEqual((bill.status, bill.amount_due), (Bill.STATUS_OPEN, D(1_110_000)))
        self.assertEqual((self.delta(self.bank_code), self.delta(PAYABLE)), (0, D(1_110_000)))
        self.assertEqual(AuditLog.objects.filter(store=self.store, action="bill.payment_voided").count(), 2)
        void_bill(bill, actor=self.owner)                                      # now the bill itself can go too
        self.assertEqual(self.delta(PAYABLE), 0)

    def test_the_pph_held_back_goes_with_it_unless_deposited(self):
        before = {a.code: a.balance for a in account_balances(self.store)}
        bill = self.bill(qty=10)
        owed = {a.code: a.balance for a in account_balances(self.store)}
        payment = self.pay(bill, 1_110_000, withholding=("pph23_jasa", None))
        held = Withholding.objects.get(source_type="bill_payment", source_id=str(payment.pk))
        self.assertGreater(held.amount, 0)
        held.deposit = WithholdingDeposit.objects.create(store=self.store, date=self.today, amount=held.amount)
        held.save(update_fields=["deposit"])
        with self.assertRaisesMessage(PayableError, "sudah disetor"):
            self.undo(payment)
        held.deposit = None
        held.save(update_fields=["deposit"])
        self.undo(payment)
        self.assertFalse(Withholding.objects.filter(pk=held.pk).exists())
        now = {a.code: a.balance for a in account_balances(self.store)}
        self.assertEqual({k: v for k, v in now.items() if v}, {k: v for k, v in owed.items() if v})
        self.assertNotEqual(now, before)

    def test_refused_when_it_would_leave_the_books_wrong(self):
        bill = self.bill(qty=10)
        payment = self.pay(bill, 1_110_000)
        with self.assertRaisesMessage(PayableError, "alasan"):
            self.undo(payment, reason=" ")
        LedgerLock.objects.update_or_create(store=self.store, defaults={"locked_through": self.today})
        with self.assertRaises(PayableError):
            self.undo(payment)
        LedgerLock.objects.filter(store=self.store).delete()
        from apps.accounting.models import BankStatementLine
        line = BankStatementLine.objects.create(store=self.store, bank_account=self.main, date=self.today,
            description="TRF", amount=D(-1_110_000), status="matched")
        booked = JournalLine.objects.get(entry__source_type="bill_payment", entry__source_id=str(payment.pk),
            account=self.main.account)
        line.matched_line = booked
        line.save(update_fields=["matched_line"])
        with self.assertRaisesMessage(PayableError, "mutasi bank"):
            self.undo(payment)
        self.assertTrue(BillPayment.objects.filter(pk=payment.pk).exists())

    def test_an_advance_is_undone_where_it_was_used(self):
        from apps.accounting import supplier_advances
        bill = self.bill(qty=10)
        used = supplier_advances.apply(bill, self.advance(1_000_000), D(500_000), on=self.today, actor=self.owner)
        with self.assertRaisesMessage(PayableError, "uang muka"):
            self.undo(used)

    def test_a_giro_is_undone_as_a_whole_and_waits_again(self):
        first, second = self.bill(qty=10), self.bill(qty=20)
        own = self.pay(second, 220_000)                                        # an ordinary transfer, not the giro's
        paper = giro.clear(self.give([(first, 1_110_000), (second, 1_000_000)]), on=self.today, bank_account=self.main)
        with self.assertRaisesMessage(PayableError, "halaman giro"):
            self.undo(first.payments.get())
        giro.undo_payment(paper, reason="belum cair di bank", actor=self.owner)
        paper.refresh_from_db()
        self.assertEqual((paper.status, paper.settled_on), (Giro.OPEN, None))
        self.assertEqual(list(BillPayment.objects.filter(bill__store=self.store)), [own])
        self.assertEqual((self.delta(self.bank_code), self.delta(PAYABLE)), (D(-220_000), D(3_110_000)))
        giro.clear(paper, on=self.today, bank_account=self.main)               # and can clear properly later
        self.assertEqual(self.delta(PAYABLE), D(1_000_000))
        with self.assertRaisesMessage(giro.GiroError, "sudah cair"):
            giro.undo_payment(giro.record(self.store, direction=Giro.IN, number="7", bank_name="BCA", amount=D(1000),
                received_on=self.today, due_date=self.today, lines=[], customer=self.customer), reason="salah")

    def test_the_pages(self):
        self.client.force_login(self.owner)
        bill = self.bill(qty=10)
        payment = self.pay(bill, 1_110_000)
        url = reverse("merchant-bill-detail", args=[bill.pk])
        self.assertContains(self.client.get(url), "Batalkan pembayaran")
        data = {"action": "void_payment", "payment": payment.pk, "reason": "salah tagihan"}
        viewer = User.objects.create_user("bpv-look", password="x")
        StoreStaff.objects.create(store=self.store, user=viewer, role="accountant")
        self.client.force_login(viewer)
        self.assertNotContains(self.client.get(url), "Batalkan pembayaran")
        self.client.post(url, data)
        self.assertTrue(BillPayment.objects.filter(pk=payment.pk).exists())
        self.client.force_login(self.owner)
        self.assertContains(self.client.post(url, data, follow=True), "tagihan terbuka lagi")
        self.assertContains(self.client.post(url, data, follow=True), "tidak ditemukan")      # pressed twice

        paper = giro.clear(self.give([(bill, 1_110_000)]), on=self.today, bank_account=self.main)
        page = reverse("merchant-giro", args=[paper.pk])
        self.assertContains(self.client.get(page), "Batalkan pencairan")
        self.assertContains(self.client.post(page, {"action": "undo", "reason": "belum cair"}, follow=True), "terbuka lagi")
        self.assertEqual([c for c in controls.run_checks(self.store, self.today) if c.status == "fail"], [])
