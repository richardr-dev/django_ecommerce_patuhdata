"""Tukar faktur: several invoices on one paper and the day the customer promises to pay. It books nothing."""
from datetime import timedelta
from decimal import Decimal

from django.contrib.auth.models import User
from django.urls import reverse
from test_sales_docs import Base

from apps.accounting.models import JournalEntry
from apps.shops.models import Customer, Store, StoreStaff
from apps.tax import credit_notes, handovers
from apps.tax.models import Invoice, InvoiceHandover
from apps.tax.posting import void_invoice
from apps.tax.services import record_payment

D = Decimal


class HandoverBase(Base):
    def paper(self, invoices, *, promise=7, ago=0, **extra):
        day = self.today - timedelta(days=ago)
        return handovers.create(self.store, customer=self.customer, name="", invoice_ids=[i.pk for i in invoices],
            handed_on=day, promised_on=None if promise is None else self.today + timedelta(days=promise),
            actor=self.owner, **extra)

    def look(self, paper):
        return handovers.describe(handovers.rows(self.store).get(pk=paper.pk), self.today)


class ServiceTests(HandoverBase):
    def test_worked_example_two_invoices_then_paid(self):
        first, second = self.invoice(), self.invoice(kabel=1)                    # 222.000 + 111.000
        due, entries = first.due_date, JournalEntry.objects.count()
        paper = self.paper([first, second])
        self.assertEqual(paper.number, f"TF/{self.today.year}/000001")
        seen = self.look(paper)
        self.assertEqual((seen.total, seen.rest, seen.state), (D(333_000), D(333_000), "wait"))
        first.refresh_from_db()
        self.assertEqual((JournalEntry.objects.count(), first.due_date), (entries, due))   # a record, not a document

        record_payment(first, D(222_000), self.today, "transfer", bank_account=self.main)
        seen = self.look(paper)
        self.assertEqual((seen.total, seen.rest, seen.state), (D(333_000), D(111_000), "wait"))
        record_payment(second, D(111_000), self.today, "transfer", bank_account=self.main)
        seen = self.look(paper)
        self.assertEqual((seen.rest, seen.state, seen.all_paid), (0, "done", True))

    def test_a_part_paid_invoice_goes_on_the_paper_for_what_is_left(self):
        invoice = self.invoice()
        record_payment(invoice, D(22_000), self.today, "transfer", bank_account=self.main)
        self.assertEqual(self.look(self.paper([invoice])).total, D(200_000))

    def test_an_invoice_is_on_one_paper_at_a_time(self):
        first, second = self.invoice(), self.invoice()
        paper = self.paper([first])
        with self.assertRaisesMessage(handovers.HandoverError, paper.number):
            self.paper([first, second])
        self.assertEqual(InvoiceHandover.objects.count(), 1)
        with self.assertRaisesMessage(handovers.HandoverError, "alasan"):
            handovers.void(paper, reason="  ")
        handovers.void(paper, reason="Salah pilih")
        again = self.paper([first, second])
        self.assertEqual(again.number, f"TF/{self.today.year}/000002")
        self.assertEqual(self.look(paper).state, "void")
        with self.assertRaisesMessage(handovers.HandoverError, "sudah dibatalkan"):
            handovers.promise(paper, promised_on=self.today)

    def test_the_promise_may_come_later_and_may_move(self):
        paper = self.paper([self.invoice()], promise=None, ago=5)
        self.assertEqual(self.look(paper).state, "ask")
        handovers.promise(paper, promised_on=self.today - timedelta(days=2), received_by=" Bu  Rina ")
        seen = self.look(paper)
        self.assertEqual((seen.state, seen.late_days, seen.received_by), ("late", 2, "Bu Rina"))
        _paper, before = handovers.promise(paper, promised_on=self.today)
        self.assertEqual(before, self.today - timedelta(days=2))
        seen = self.look(paper)
        self.assertEqual((seen.state, seen.received_by), ("wait", "Bu Rina"))       # today is not late; the name stays
        with self.assertRaisesMessage(handovers.HandoverError, "tidak boleh sebelum"):
            handovers.promise(paper, promised_on=self.today - timedelta(days=6))

    def test_what_is_refused(self):
        invoice, other = self.invoice(), Customer.objects.create(store=self.store, name="Sari")
        with self.assertRaisesMessage(handovers.HandoverError, "Centang"):
            self.paper([])
        with self.assertRaisesMessage(handovers.HandoverError, "tidak ditemukan"):     # someone else's invoice
            handovers.create(self.store, customer=other, name="", invoice_ids=[invoice.pk], handed_on=self.today)
        with self.assertRaisesMessage(handovers.HandoverError, "paling jauh"):
            self.paper([invoice], ago=-40, promise=50)
        record_payment(invoice, D(222_000), self.today, "transfer", bank_account=self.main)
        with self.assertRaisesMessage(handovers.HandoverError, "sudah lunas"):
            self.paper([invoice])
        self.assertFalse(InvoiceHandover.objects.exists())

    def test_voided_and_credited_invoices_are_settled_but_not_called_paid(self):
        first, second = self.invoice(), self.invoice(kabel=1)
        paper = self.paper([first, second], promise=0)
        void_invoice(first)
        self.assertEqual((self.look(paper).rest, self.look(paper).state), (D(111_000), "wait"))
        credit_notes.create_credit_note(second, lines=self.lines(second), issued_on=self.today)
        seen = self.look(paper)
        self.assertEqual((seen.rest, seen.state, seen.all_paid), (0, "done", False))
        self.assertEqual([row.pk for row in handovers.in_state(handovers.rows(self.store), "done", self.today)], [paper.pk])

    def test_filters_agree_with_the_state_shown(self):
        papers = [self.paper([self.invoice()], promise=None), self.paper([self.invoice()], promise=3),
            self.paper([self.invoice()], promise=-1, ago=4), self.paper([self.invoice()]), self.paper([self.invoice()])]
        handovers.void(papers[3], reason="x")
        record_payment(papers[4].lines.get().invoice, D(222_000), self.today, "transfer", bank_account=self.main)
        for state, _label in handovers.STATES:
            found = handovers.in_state(handovers.rows(self.store), state, self.today)
            self.assertEqual([handovers.describe(row, self.today).state for row in found], [state])

    def test_promises_list_the_late_ones_first_then_the_coming_week(self):
        soon, late = self.paper([self.invoice()], promise=7), self.paper([self.invoice()], promise=-3, ago=5)
        self.paper([self.invoice()], promise=8)
        self.paper([self.invoice()], promise=None)
        self.assertEqual([row.pk for row in handovers.promises(self.store, self.today)], [late.pk, soon.pk])


class PageTests(HandoverBase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.owner)

    def post(self, invoices, **extra):
        return self.client.post(reverse("merchant-handover-new"), {"untuk": str(self.customer.pk), "idem": "k1",
            "invoice": [str(i.pk) for i in invoices], "handed_on": self.today.isoformat(), "promised_on": "", **extra})

    def test_from_the_form_to_the_print_and_the_promise(self):
        first, second = self.invoice(), self.invoice(kabel=1)
        form = self.client.get(reverse("merchant-handover-new"), {"untuk": str(self.customer.pk)})
        self.assertContains(form, first.number)
        self.assertContains(form, 'name="invoice"', count=2)
        done = self.post([first, second])
        paper = InvoiceHandover.objects.get()
        self.assertRedirects(done, reverse("merchant-handover", args=[paper.pk]))
        self.assertRedirects(self.post([first, second]), reverse("merchant-handover", args=[paper.pk]))   # sent twice
        self.assertEqual(InvoiceHandover.objects.count(), 1)

        sheet = self.client.get(reverse("merchant-handover-print", args=[paper.pk]))
        self.assertContains(sheet, "TANDA TERIMA FAKTUR")
        self.assertContains(sheet, "Rp333.000")
        self.assertContains(sheet, 'class="line"')                                 # room to write the day by hand

        page = self.client.post(reverse("merchant-handover", args=[paper.pk]), {"action": "promise",
            "promised_on": (self.today + timedelta(days=4)).isoformat(), "received_by": "Rina"}, follow=True)
        self.assertContains(page, "Menunggu bayar")
        self.assertContains(page, "Janji bayar dicatat")
        self.assertNotContains(self.client.get(reverse("merchant-handover-print", args=[paper.pk])), 'class="line"')
        self.assertContains(self.client.get(reverse("merchant-handovers")), paper.number)
        self.assertContains(self.client.get(reverse("merchant-invoice-detail", args=[first.pk])), paper.number)
        self.assertContains(self.client.get(reverse("merchant-receivables")), 'id="janji-bayar"')
        self.assertContains(self.client.get(reverse("merchant-receive-payment"), {"customer": str(self.customer.pk)}), first.number)
        taken = self.client.get(reverse("merchant-handover-new"), {"untuk": str(self.customer.pk)})
        self.assertNotContains(taken, 'name="invoice"')
        self.assertContains(taken, "Sudah di")

    def test_a_refusal_keeps_what_was_typed_and_the_key(self):
        invoice = self.invoice()
        page = self.post([invoice], promised_on=(self.today - timedelta(days=1)).isoformat(), received_by="Rina")
        self.assertContains(page, "tidak boleh sebelum")
        self.assertContains(page, 'value="Rina"')
        self.assertContains(page, " checked")
        self.assertEqual(self.post([invoice]).status_code, 302)

    def test_a_buyer_who_is_not_in_pelanggan(self):
        invoice = self.invoice(crm=False)
        self.assertContains(self.client.get(reverse("merchant-handover-new")), 'value="nama:Budi"')
        self.assertEqual(self.post([invoice], untuk="nama:Budi").status_code, 302)
        paper = InvoiceHandover.objects.get()
        self.assertEqual((paper.party_name, paper.customer), ("Budi", None))
        self.assertContains(self.client.get(reverse("merchant-handover", args=[paper.pk])), "?buyer=Budi")
        self.assertContains(self.client.get(reverse("merchant-receive-payment"), {"buyer": "Budi"}), invoice.number)

    def test_who_may_and_another_company(self):
        paper = self.paper([self.invoice()])
        url = reverse("merchant-handover", args=[paper.pk])
        viewer = User.objects.create_user("tf-viewer")
        StoreStaff.objects.create(store=self.store, user=viewer, role="viewer")
        self.client.force_login(viewer)
        self.assertNotContains(self.client.get(url), 'id="tf-promise"')
        self.assertEqual(self.client.post(url, {"action": "void", "reason": "x"}).status_code, 404)
        self.assertEqual(self.client.get(reverse("merchant-handover-new")).status_code, 404)
        stranger = User.objects.create_user("tf-other")
        Store.objects.create(owner=stranger, name="Lain", slug="toko-lain-tf")
        self.client.force_login(stranger)
        for name in ("merchant-handover", "merchant-handover-print"):
            self.assertEqual(self.client.get(reverse(name, args=[paper.pk])).status_code, 404)

    def test_the_list_runs_a_fixed_number_of_queries(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        url = reverse("merchant-handovers")
        self.paper([self.invoice()])
        self.client.get(url)
        counts = []
        for _ in range(2):
            with CaptureQueriesContext(connection) as seen:
                self.client.get(url)
            counts.append(len(seen))
            for _n in range(4):
                self.paper([self.invoice(), self.invoice()])
        self.assertEqual(counts[0], counts[1])
        self.assertEqual(Invoice.objects.count(), 17)
