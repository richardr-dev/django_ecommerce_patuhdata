"""Giro & cek mundur: a promise of money. Nothing is booked until the bank pays it."""
from datetime import timedelta
from decimal import Decimal

from django.contrib.auth.models import User
from django.urls import reverse
from test_supplier_advances import AdvanceBase

from apps.accounting import approvals, cash_forecast
from apps.accounting.ledger import CUSTOMER_CREDIT, PAYABLE, RECEIVABLE
from apps.accounting.models import ApprovalPolicy, ApprovalRequest, Bill, JournalEntry
from apps.accounting.todo import todo_items
from apps.shops.models import StoreStaff
from apps.tax import giro, receipts, reminders
from apps.tax.models import CustomerReceipt, Giro, Invoice, ReminderPolicy
from apps.tax.services import record_payment

D = Decimal


class GiroBase(AdvanceBase):
    def take(self, lines, amount, *, number="001", days=30, ago=0, **extra):
        return giro.record(self.store, direction=Giro.IN, number=number, bank_name="bca", amount=D(amount),
            received_on=self.today - timedelta(days=ago), due_date=self.today + timedelta(days=days),
            lines=[(i.pk, D(v)) for i, v in lines], customer=self.customer, actor=self.owner, **extra)

    def give(self, lines, *, number="S1", days=30):
        return giro.record(self.store, direction=Giro.OUT, number=number, bank_name="BCA", amount=0,
            received_on=self.today, due_date=self.today + timedelta(days=days), lines=[(b.pk, D(v)) for b, v in lines],
            supplier=self.supplier, bank_account=self.main, actor=self.owner)


class IncomingTests(GiroBase):
    def test_worked_example_waits_then_clears(self):
        invoice = self.invoice()                                                # 222.000
        entries = JournalEntry.objects.count()
        paper = self.take([(invoice, 222_000)], 222_000)
        self.assertEqual(JournalEntry.objects.count(), entries)                 # a promise is not an entry
        self.assertEqual(self.delta(RECEIVABLE), D(222_000))

        giro.clear(paper, on=self.today, bank_account=self.main, actor=self.owner)
        invoice.refresh_from_db()
        paper.refresh_from_db()
        self.assertEqual((invoice.status, paper.status), (Invoice.STATUS_PAID, Giro.CLEARED))
        self.assertEqual((self.delta(self.bank_code), self.delta(RECEIVABLE)), (D(222_000), 0))
        self.assertEqual(paper.receipt.reference, "Giro BCA 001")
        with self.assertRaisesMessage(giro.GiroError, "sudah cair"):            # pressed twice: booked once
            giro.clear(paper, on=self.today, bank_account=self.main)
        self.assertEqual(CustomerReceipt.objects.count(), 1)

    def test_refused_by_the_bank_books_nothing_and_the_number_may_be_used_again(self):
        invoice = self.invoice()
        paper = self.take([(invoice, 222_000)], 222_000)
        entries = JournalEntry.objects.count()
        with self.assertRaisesMessage(giro.GiroError, "alasan"):
            giro.bounce(paper, on=self.today, reason=" ")
        giro.bounce(paper, on=self.today, reason="Saldo tidak cukup")
        invoice.refresh_from_db()
        self.assertEqual((invoice.amount_due, JournalEntry.objects.count()), (D(222_000), entries))
        self.take([(invoice, 222_000)], 222_000)                                 # presented again

    def test_paid_another_way_meanwhile_becomes_credit(self):
        invoice = self.invoice()
        paper = self.take([(invoice, 222_000)], 222_000)
        record_payment(invoice, D(200_000), self.today, "transfer", bank_account=self.main)
        giro.clear(paper, on=self.today, bank_account=self.main)
        invoice.refresh_from_db()
        self.assertEqual(invoice.status, Invoice.STATUS_PAID)
        self.assertEqual(self.delta(CUSTOMER_CREDIT), D(200_000))

    def test_voiding_the_receipt_puts_the_giro_back(self):
        invoice = self.invoice()
        paper = giro.clear(self.take([(invoice, 222_000)], 222_000), on=self.today, bank_account=self.main)
        receipts.void_receipt(paper.receipt, actor=self.owner)
        paper.refresh_from_db()
        self.assertEqual((paper.status, paper.receipt, paper.settled_on), (Giro.OPEN, None, None))
        self.assertEqual(self.delta(self.bank_code), 0)

    def test_what_is_refused(self):
        invoice = self.invoice()
        self.take([(invoice, 200_000)], 200_000)
        for text, call in {
            "sudah dicatat": lambda: self.take([], 5_000),
            "sudah dijanjikan giro lain": lambda: self.take([(invoice, 100_000)], 100_000, number="2"),
            "melebihi nilai giro": lambda: self.take([(invoice, 22_000)], 10_000, number="2"),
            "lebih dari nol": lambda: self.take([], 0, number="2"),
            "tidak boleh sebelum": lambda: self.take([], 5_000, number="2", days=-1),
        }.items():
            with self.subTest(text), self.assertRaisesMessage(giro.GiroError, text):
                call()
        paper = Giro.objects.get()
        with self.assertRaisesMessage(giro.GiroError, "masa depan"):
            giro.clear(paper, on=self.today + timedelta(days=1), bank_account=self.main)
        with self.assertRaisesMessage(giro.GiroError, "Pilih rekening"):
            giro.clear(paper, on=self.today)


class OutgoingTests(GiroBase):
    def test_bill_stays_owed_until_it_clears(self):
        first, second = self.bill(qty=10), self.bill(qty=20)                    # 1.110.000 and 2.220.000
        paper = self.give([(first, 1_110_000), (second, 1_000_000)])
        self.assertEqual((paper.amount, self.delta(PAYABLE)), (D(2_110_000), D(3_330_000)))
        giro.clear(paper, on=self.today, bank_account=self.main)
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual((first.status, second.amount_due), (Bill.STATUS_PAID, D(1_220_000)))
        self.assertEqual((self.delta(self.bank_code), self.delta(PAYABLE)), (D(-2_110_000), D(1_220_000)))

    def test_a_bill_paid_meanwhile_refuses_and_nothing_is_half_done(self):
        from apps.accounting.payables import pay_bill
        first, second = self.bill(qty=10), self.bill(qty=20)
        paper = self.give([(first, 1_110_000), (second, 2_220_000)])
        pay_bill(second, amount=D(2_220_000), paid_on=self.today, bank_account=self.main)
        with self.assertRaisesMessage(giro.GiroError, "catat lagi"):
            giro.clear(paper, on=self.today, bank_account=self.main)
        paper.refresh_from_db()
        first.refresh_from_db()
        self.assertEqual((paper.status, first.amount_due), (Giro.OPEN, D(1_110_000)))

    def test_a_large_giro_waits_for_another_approver(self):
        finance = User.objects.create_user("giro-fin", password="x")
        StoreStaff.objects.create(store=self.store, user=finance, role="finance")
        ApprovalPolicy.objects.create(store=self.store, kind="bill_payment", threshold=D(1_000_000), enabled=True)
        bill = self.bill(qty=10)
        self.client.force_login(finance)
        self.client.post(reverse("merchant-giro-new"), {"arah": "out", "supplier": self.supplier.pk, "number": "9",
            "bank_name": "BCA", "received_on": self.today, "due_date": self.today, "bank_account": self.main.pk,
            f"line_{bill.pk}": "1.110.000", "idem": "g"})
        self.assertFalse(Giro.objects.exists())
        approvals.approve(ApprovalRequest.objects.get(), self.owner)
        self.assertEqual(Giro.objects.get().amount, D(1_110_000))


class AroundItTests(GiroBase):
    def test_forecast_uses_the_giro_date_once(self):
        invoice, bill = self.invoice(due_days=7), self.bill(qty=10)
        before = cash_forecast.build(self.store, self.today)
        self.take([(invoice, 222_000)], 222_000, days=40)
        self.give([(bill, 1_110_000)], days=50)
        after = cash_forecast.build(self.store, self.today)
        self.assertEqual((after["total_in"], after["total_out"]), (before["total_in"], before["total_out"]))
        self.assertEqual({(i["kind"], i["amount"]) for w in after["weeks"] for i in w.items if i["kind"] in ("giro", "invoice", "bill")},
            {("giro", D(222_000)), ("giro", D(1_110_000))})

    def test_no_reminder_while_a_giro_covers_the_invoice(self):
        invoice = self.invoice(days_ago=10, due_days=7)                          # three days late
        ReminderPolicy.objects.update_or_create(store=self.store, defaults={"enabled": True, "days_after": "3"})
        self.assertEqual(len(reminders.due_today(self.store, self.today)), 1)
        self.take([(invoice, 222_000)], 222_000, days=5)
        self.assertEqual(reminders.due_today(self.store, self.today), [])

    def test_beranda_says_when_one_is_due(self):
        self.take([(self.invoice(), 222_000)], 222_000, days=0)
        self.assertIn("giro pelanggan sudah jatuh tempo, belum dicairkan",
            [i["label"] for i in todo_items(self.store, self.today)])


class PageTests(GiroBase):
    def test_record_and_clear_through_the_pages(self):
        invoice = self.invoice()
        self.client.force_login(self.owner)
        url = reverse("merchant-giro-new")
        self.assertContains(self.client.get(url, {"customer": self.customer.pk}), invoice.number)
        post = {"arah": "in", "customer": self.customer.pk, "number": "77", "bank_name": "Mandiri", "amount": "222.000",
            "received_on": self.today, "due_date": self.today, f"line_{invoice.pk}": "222.000", "idem": "k"}
        self.client.post(url, post)
        self.client.post(url, post)
        paper = Giro.objects.get()                                               # a double submit writes one
        detail = reverse("merchant-giro", args=[paper.pk])
        self.assertContains(self.client.get(detail), "Sudah cair")
        self.assertNotContains(self.client.get(detail), "baru jatuh tempo")
        later = self.take([], 5_000, number="later")
        self.assertContains(self.client.get(reverse("merchant-giro", args=[later.pk])), "baru jatuh tempo")
        later.delete()
        self.assertContains(self.client.get(reverse("merchant-giros")), "MANDIRI 77")
        self.assertContains(self.client.get(reverse("merchant-invoice-detail", args=[invoice.pk])), "Giro MANDIRI 77")
        self.client.post(detail, {"action": "clear", "on": self.today, "bank_account": self.main.pk})
        invoice.refresh_from_db()
        self.assertEqual(invoice.status, Invoice.STATUS_PAID)
        self.assertContains(self.client.get(detail), paper.__class__.objects.get().receipt.number)

    def test_bill_page_and_supplier_form(self):
        bill = self.bill(qty=10)
        paper = self.give([(bill, 1_110_000)])
        self.client.force_login(self.owner)
        self.assertContains(self.client.get(reverse("merchant-bill-detail", args=[bill.pk])), paper.label)
        self.assertContains(self.client.get(reverse("merchant-giro-new"), {"arah": "out", "supplier": self.supplier.pk}),
            "sudah dengan giro lain")
        self.assertContains(self.client.get(reverse("merchant-giro", args=[paper.pk])), "Keluar dari")

    def test_sales_staff_do_not_see_supplier_giros(self):
        staff = User.objects.create_user("giro-ops", password="x")
        StoreStaff.objects.create(store=self.store, user=staff, role="ops")
        paper = self.give([(self.bill(qty=10), 1_110_000)])
        self.client.force_login(staff)
        self.assertNotContains(self.client.get(reverse("merchant-giros")), "PT Kain")
        self.assertEqual(self.client.get(reverse("merchant-giro", args=[paper.pk])).status_code, 404)
        self.assertEqual(self.client.get(reverse("merchant-giro-new"), {"arah": "out"}).status_code, 404)
