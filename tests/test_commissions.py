"""Komisi penjual in the books (2026-12-10, sales gap list): a finished month's commission is booked on its last day
and paid from a money account, PPh 21 optionally held back.

Worked example (last month; the sales of test_salespeople): Rina (2%) sold Budi 270.000 and took 45.000 back → net
225.000 → komisi faktur 4.500. Booked on the month's last day: Dr 6220 Komisi penjualan 4.500 / Cr 2175 Utang komisi
4.500. Paid today from Kas & bank utama with PPh 21 bukan pegawai (50% x 4.500 = 2.250 at 5% = 112,5 → 113): Dr 2175 4.500 /
Cr Kas 4.387 / Cr 2150 Utang PPh 113, and a bukti potong of 113. 2175 is then 0 and the check is clean. Voiding the
payment owes 4.500 again and removes the bukti potong; voiding the booking reverses it and the month can be booked
again."""
from datetime import timedelta
from decimal import Decimal

from django.contrib.auth.models import User
from django.urls import reverse
from test_sales_docs import Base

from apps.accounting import approvals, controls
from apps.accounting.bank import bank_accounts
from apps.accounting.controls import _balances
from apps.accounting.ledger import live_entry
from apps.accounting.models import ApprovalPolicy, ApprovalRequest, Withholding
from apps.shops.models import StoreStaff
from apps.tax import commissions, salespeople
from apps.tax.credit_notes import create_credit_note
from apps.tax.sales import create_sales_invoice

D = Decimal


class CommissionTests(Base):
    def setUp(self):
        super().setUp()
        self.month = (self.today.replace(day=1) - timedelta(days=1)).replace(day=1)
        self.rina = salespeople.save(self.store, name="Rina", commission_rate="2", actor=self.owner)
        self.customer.salesperson = self.rina
        self.customer.save(update_fields=["salesperson"])
        sold = self.month + timedelta(days=4)
        invoice = create_sales_invoice(self.store, buyer_name="Budi", customer=self.customer, on_credit=True,
            discount=D(30_000), issued_on=sold, lines=[
                {"product": self.kabel, "qty": 2, "unit_price": D(100_000)},
                {"product": self.lampu, "qty": 2, "unit_price": D(50_000)}])
        lamp = invoice.items.get(product=self.lampu)
        create_credit_note(invoice, issued_on=sold, lines=[{"item": lamp, "description": "Lampu", "quantity": 1,
            "unit_price": D(45_000), "restock": True}])
        self.kas = bank_accounts(self.store)[0]

    def amounts(self, source_type, pk):
        entry = live_entry(self.store, source_type, pk)
        return {line.account.code: line.debit - line.credit for line in entry.lines.select_related("account")}

    def tie(self):
        return controls.commission_tie(self.store, self.today, _balances(self.store))

    def test_worked_example(self):
        (rina,) = commissions.book_month(self.store, self.month, basis="faktur", actor=self.owner)
        self.assertEqual((rina.salesperson, rina.base_amount, rina.amount, rina.booked_on),
            (self.rina, D(225_000), D(4_500), commissions.month_end(self.month)))
        self.assertEqual(self.amounts("sales_commission", rina.pk), {"6220": D(4_500), "2175": D(-4_500)})
        self.assertEqual((self.tie().status, commissions.open_amount(self.store)), ("ok", D(4_500)))
        paid, waiting = commissions.pay(rina, paid_on=self.today, bank_account=self.kas,
            pph_kind="pph21_bukan_pegawai", actor=self.owner)
        self.assertIsNone(waiting)
        self.assertEqual((paid.withheld, paid.paid_out), (D(113), D(4_387)))
        self.assertEqual(self.amounts("sales_commission_pay", rina.pk),
            {"2175": D(4_500), self.kas.account.code: D(-4_387), "2150": D(-113)})
        held = Withholding.objects.get(source_type="sales_commission", source_id=str(rina.pk))
        self.assertEqual((held.amount, held.kind, held.payee_name), (D(113), "pph21_bukan_pegawai", "Rina"))
        self.assertEqual((self.tie().status, commissions.open_amount(self.store)), ("ok", D(0)))
        self.assertEqual(controls.withholding_tie(self.store, self.today, _balances(self.store)).status, "ok")
        commissions.void_payment(paid, reason="Salah rekening", actor=self.owner)
        self.assertFalse(Withholding.objects.filter(source_type="sales_commission").exists())
        self.assertEqual((self.tie().status, commissions.open_amount(self.store)), ("ok", D(4_500)))
        commissions.void(paid, reason="Tarif salah", actor=self.owner)
        self.assertEqual((self.tie().status, commissions.open_amount(self.store)), ("ok", D(0)))
        self.assertEqual(len(commissions.book_month(self.store, self.month, basis="faktur", actor=self.owner)), 1)

    def test_refusals(self):
        with self.assertRaisesMessage(commissions.CommissionError, "belum selesai"):
            commissions.book_month(self.store, self.today, basis="faktur", actor=self.owner)
        (rina,) = commissions.book_month(self.store, self.month, basis="faktur", actor=self.owner)
        with self.assertRaisesMessage(commissions.CommissionError, "Tidak ada komisi"):
            commissions.book_month(self.store, self.month, basis="faktur", actor=self.owner)   # booked once
        earlier = (self.month - timedelta(days=1)).replace(day=1)
        with self.assertRaisesMessage(commissions.CommissionError, "Pakai dasar yang sama"):
            commissions.book_month(self.store, earlier, basis="lunas", actor=self.owner)
        with self.assertRaisesMessage(commissions.CommissionError, "sebelum komisi dibukukan"):
            commissions.pay(rina, paid_on=self.month, bank_account=self.kas, actor=self.owner)
        commissions.pay(rina, paid_on=self.today, bank_account=self.kas, actor=self.owner)
        with self.assertRaisesMessage(commissions.CommissionError, "Batalkan pembayarannya dulu"):
            commissions.void(rina, reason="x", actor=self.owner)
        with self.assertRaisesMessage(commissions.CommissionError, "sudah dibayar"):
            commissions.pay(rina, paid_on=self.today, bank_account=self.kas, actor=self.owner)

    def test_a_payment_above_the_threshold_waits_for_a_second_person(self):
        manager = User.objects.create_user("cm-manager")
        StoreStaff.objects.create(store=self.store, user=manager, role="manager")
        ApprovalPolicy.objects.create(store=self.store, kind="commission_pay", threshold=1_000, enabled=True)
        (rina,) = commissions.book_month(self.store, self.month, basis="faktur", actor=self.owner)
        rina, request = commissions.pay(rina, paid_on=self.today, bank_account=self.kas, actor=self.owner)
        self.assertTrue(rina.payment_pending)
        self.assertIsNone(live_entry(self.store, "sales_commission_pay", rina.pk))
        approvals.approve(request, manager)
        rina.refresh_from_db()
        self.assertEqual((rina.paid_on, rina.payment_pending, rina.paid_by), (self.today, False, self.owner))
        self.assertEqual(self.tie().status, "ok")
        self.assertEqual(ApprovalRequest.objects.get().status, ApprovalRequest.APPROVED)

    def test_the_page_books_and_pays(self):
        self.client.force_login(self.owner)
        url = reverse("merchant-salespeople")
        self.assertContains(self.client.get(url), "Komisi dibukukan")
        self.client.post(url, {"action": "commission_book", "bulan": f"{self.month:%Y-%m}", "dasar": "faktur",
            "idem": "k1"})
        self.client.post(url, {"action": "commission_book", "bulan": f"{self.month:%Y-%m}", "dasar": "faktur",
            "idem": "k1"})                                                    # a double click books once
        rina = commissions.live(self.store).get()
        self.client.post(url, {"action": "commission_pay", "commission": rina.pk, "paid_on": self.today.isoformat(),
            "bank_account": self.kas.pk, "pph_kind": "", "idem": "p1"})
        rina.refresh_from_db()
        self.assertEqual((rina.paid_on, rina.withheld), (self.today, D(0)))
        page = self.client.get(url)
        self.assertContains(page, "Dibayar")
        self.assertEqual(page.context["commission_open"], D(0))
