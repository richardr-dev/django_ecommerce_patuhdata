"""A sales invoice is final once issued (tax/invoice_rules.py), as in an ERP: lines, amounts, date and the buyer's
tax identity stay as issued; corrections go through a credit note or Batalkan & terbitkan ulang; a void needs a
reason and never takes received money back silently (the payment is cancelled first)."""
from datetime import timedelta
from decimal import Decimal

from django.urls import reverse
from test_sales_docs import Base

from apps.accounting.controls import _balances, invoice_open_balance
from apps.accounting.models import JournalEntry
from apps.shops.models import AuditLog
from apps.tax import invoice_rules
from apps.tax.models import Invoice, InvoicePayment
from apps.tax.receipts import receive_payment
from apps.tax.sales import invoice_lines, invoice_locks, update_sales_invoice
from apps.tax.services import InvoiceError, record_payment

D = Decimal


class RigidInvoiceTests(Base):
    def setUp(self):
        super().setUp()
        self.store.lock_issued_invoices = True
        self.store.save(update_fields=["lock_issued_invoices"])
        self.client.force_login(self.owner)

    def tie(self):
        return invoice_open_balance(self.store, self.today, _balances(self.store)).status

    def edit(self, invoice, **change):
        fields = {"buyer_name": "Budi", "issued_on": invoice.issued_on, "due_date": invoice.due_date, "notes": "",
            "customer": self.customer, "buyer_address": invoice.buyer_address, "buyer_npwp": invoice.buyer_npwp}
        fields.update(change)
        return update_sales_invoice(Invoice.objects.get(pk=invoice.pk), **fields)

    def test_an_issued_invoice_keeps_its_lines_amounts_date_and_buyer(self):
        invoice = self.invoice()
        self.assertIn(invoice_rules.LOCK_REASON, invoice_locks(invoice))
        lines = invoice_lines(invoice)
        lines[0]["qty"] = 3
        with self.assertRaisesMessage(InvoiceError, "nota kredit"):
            self.edit(invoice, lines=lines)
        with self.assertRaisesMessage(InvoiceError, "tanggal invoice"):
            self.edit(invoice, issued_on=invoice.issued_on.replace(day=1) if invoice.issued_on.day > 1
                else invoice.issued_on.replace(day=2))
        with self.assertRaisesMessage(InvoiceError, "nama pembeli"):
            self.edit(invoice, buyer_name="Andi")
        with self.assertRaisesMessage(InvoiceError, "NPWP"):
            self.edit(invoice, buyer_npwp="0987654321098765")
        # what does not touch the books or the faktur still changes
        later = invoice.due_date.replace(year=invoice.due_date.year + 1)
        edited = self.edit(invoice, due_date=later, notes="Kirim lewat JNE")
        self.assertEqual((edited.due_date, edited.notes, edited.total), (later, "Kirim lewat JNE", D(222_000)))

    def test_the_edit_form_keeps_the_issued_buyer_and_date(self):
        invoice = self.invoice()
        page = self.client.get(reverse("merchant-invoice-edit", args=[invoice.pk]))
        self.assertContains(page, "sudah terbit dan final")
        self.assertContains(page, 'id="f-name" readonly')
        self.client.post(reverse("merchant-invoice-edit", args=[invoice.pk]), {"buyer_name": "Orang Lain",
            "issued_on": "2020-01-01", "notes": "catatan baru", "due_date": invoice.due_date.isoformat(),
            "buyer_npwp": "1111111111111111", "address": "Jl. Lain"})
        invoice.refresh_from_db()
        self.assertEqual((invoice.buyer_name, invoice.issued_on, invoice.buyer_npwp, invoice.notes),
            ("Budi", self.today, "", "catatan baru"))
        self.assertEqual(invoice.total, D(222_000))

    def test_without_the_switch_an_unpaid_invoice_is_still_editable(self):
        self.store.lock_issued_invoices = False
        self.store.save(update_fields=["lock_issued_invoices"])
        invoice = self.invoice()
        lines = invoice_lines(invoice)
        lines[0]["qty"] = 3
        self.assertEqual(self.edit(invoice, lines=lines).total, D(333_000))

    def test_a_void_needs_a_reason_and_keeps_it(self):
        invoice = self.invoice()
        url = reverse("merchant-invoice-delete", args=[invoice.pk])
        self.client.post(url, {"reason": ""})
        invoice.refresh_from_db()
        self.assertEqual(invoice.status, Invoice.STATUS_ISSUED)
        self.client.post(url, {"reason": "Salah pelanggan"})
        invoice.refresh_from_db()
        self.assertEqual((invoice.status, invoice.void_reason, invoice.voided_by), ("void", "Salah pelanggan",
            self.owner))
        self.assertEqual(self.on_hand(self.kabel), 100)
        self.assertTrue(AuditLog.objects.filter(action="invoice.voided", object_id=str(invoice.pk),
            details__reason="Salah pelanggan").exists())
        self.assertContains(self.client.get(reverse("merchant-invoice-detail", args=[invoice.pk])), "Salah pelanggan")
        self.assertEqual(self.tie(), "ok")

    def test_a_paid_invoice_is_voided_only_after_its_payment(self):
        """222.000 on credit, 100.000 received by transfer: the void is refused; cancelling the payment reverses its
        entry (bank back down, Piutang back up) and reopens the invoice; then it voids."""
        invoice = self.invoice()
        record_payment(invoice, D(100_000), self.today, "transfer", user=self.owner, bank_account=self.main)
        invoice.refresh_from_db()
        self.assertEqual(invoice.status, Invoice.STATUS_PARTIAL)
        with self.assertRaisesMessage(InvoiceError, "Batalkan pembayaran"):
            invoice_rules.void_by_person(invoice, reason="Salah harga", actor=self.owner)
        page = self.client.get(reverse("merchant-invoice-detail", args=[invoice.pk]))
        self.assertContains(page, "Batalkan pembayaran")
        payment = invoice.payments.get()
        with self.assertRaisesMessage(InvoiceError, "alasan"):
            invoice_rules.void_payment(payment, reason="", actor=self.owner)
        self.client.post(reverse("merchant-invoice-detail", args=[invoice.pk]), {"action": "void_payment",
            "payment": payment.pk, "reason": "Transfer ditolak bank"})
        invoice.refresh_from_db()
        self.assertEqual((invoice.status, invoice.payments.count()), (Invoice.STATUS_ISSUED, 0))
        entry = JournalEntry.objects.get(store=self.store, source_type="invoice_payment", source_id=str(payment.pk))
        self.assertTrue(entry.superseded)   # kept and reversed, never deleted
        self.assertEqual(self.tie(), "ok")
        invoice_rules.void_by_person(invoice, reason="Salah harga", actor=self.owner)
        self.assertEqual(Invoice.objects.get(pk=invoice.pk).status, "void")

    def test_a_cash_sale_voids_with_its_own_payment(self):
        invoice = self.invoice(credit=False)
        self.assertEqual(invoice.status, Invoice.STATUS_PAID)
        self.assertEqual(invoice_rules.money_payments(invoice), [])
        invoice_rules.void_by_person(invoice, reason="Pembeli batal", actor=self.owner)
        self.assertEqual(Invoice.objects.get(pk=invoice.pk).status, "void")
        self.assertEqual(self.tie(), "ok")

    def test_a_payment_from_a_receipt_is_cancelled_with_the_receipt(self):
        invoice = self.invoice()
        receive_payment(self.store, customer=self.customer, buyer_name="Budi", date=self.today, amount=D(50_000),
            method="transfer", allocations=[(invoice, D(50_000))], bank_account=self.main, actor=self.owner)
        with self.assertRaisesMessage(InvoiceError, "penerimaan"):
            invoice_rules.void_payment(invoice.payments.get(), reason="Salah invoice", actor=self.owner)

    def test_batalkan_dan_terbitkan_ulang(self):
        """Void with a reason and reissue: the copy opens, is corrected (3 units instead of 2) and saved under a new
        number; the old invoice points to it and both pages say so."""
        old = self.invoice()
        response = self.client.post(reverse("merchant-invoice-delete", args=[old.pk]),
            {"reason": "Salah jumlah", "reissue": "1"})
        self.assertRedirects(response, reverse("merchant-invoice-duplicate", args=[old.pk]) + f"?replaces={old.pk}",
            fetch_redirect_response=False)
        page = self.client.get(response["Location"])
        self.assertContains(page, f"Terbitkan ulang pengganti {old.number}")
        self.assertContains(page, f'name="replaces" value="{old.pk}"')
        self.client.post(reverse("merchant-invoice-duplicate", args=[old.pk]), {"idem": "reissue-1",
            "replaces": str(old.pk), "customer_id": str(self.customer.pk), "buyer_name": "Budi",
            "issued_on": self.today.isoformat(), "payment_status": "credit", "channel": "manual",
            "product[]": [str(self.kabel.pk)], "description[]": [""], "qty[]": ["3"], "unit_price[]": ["100000"],
            "line_discount[]": [""], "unit[]": [""], "note[]": [""], "code[]": [""]})
        old.refresh_from_db()
        new = old.replaced_by
        self.assertIsNotNone(new)
        self.assertNotEqual(new.number, old.number)
        self.assertEqual(new.total, D(333_000))
        self.assertEqual(self.on_hand(self.kabel), 97)
        self.assertContains(self.client.get(reverse("merchant-invoice-detail", args=[old.pk])), new.number)
        self.assertContains(self.client.get(reverse("merchant-invoice-detail", args=[new.pk])),
            "Diterbitkan ulang menggantikan")
        self.assertEqual(self.tie(), "ok")

    def test_the_switch_on_tampilan_invoice(self):
        url = reverse("merchant-invoice-style")
        self.assertContains(self.client.get(url), "Kunci invoice setelah terbit")
        self.client.post(url, {"action": "rules"})
        self.store.refresh_from_db()
        self.assertFalse(self.store.lock_issued_invoices)
        self.client.post(url, {"action": "rules", "lock_issued_invoices": "1"})
        self.store.refresh_from_db()
        self.assertTrue(self.store.lock_issued_invoices)
        self.assertTrue(AuditLog.objects.filter(action="invoice_rules.lock_on").exists())

    def test_writeoff_is_cancelled_like_a_payment(self):
        from apps.tax.writeoff import write_off_invoice
        invoice = self.invoice()
        write_off_invoice(invoice, date=self.today, reason="Pailit", actor=self.owner)
        payment = InvoicePayment.objects.get(invoice=invoice)
        invoice_rules.void_payment(payment, reason="Pembeli ternyata bayar", actor=self.owner)
        invoice.refresh_from_db()
        self.assertEqual(invoice.status, Invoice.STATUS_ISSUED)
        self.assertEqual(self.tie(), "ok")


class AuditTrailOfInvoiceTests(Base):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.owner)

    def test_the_history_says_what_an_edit_changed(self):
        invoice = self.invoice()
        later = invoice.due_date.replace(year=invoice.due_date.year + 1)
        self.client.post(reverse("merchant-invoice-edit", args=[invoice.pk]), {"buyer_name": "Budi",
            "customer_id": str(self.customer.pk), "issued_on": invoice.issued_on.isoformat(),
            "due_date": later.isoformat(), "notes": "Kirim lewat JNE", "address": invoice.buyer_address,
            "product[]": [str(self.kabel.pk)], "description[]": [""], "qty[]": ["2"], "unit_price[]": ["100000"],
            "line_discount[]": [""], "unit[]": [""], "note[]": [""], "code[]": [""]})
        row = AuditLog.objects.get(action="invoice.updated", object_id=str(invoice.pk))
        self.assertIn("Catatan: - → Kirim lewat JNE", row.details["changes"])
        self.assertIn("Jatuh tempo:", row.details["changes"])
        self.assertNotIn("Total", row.details["changes"])
        self.assertContains(self.client.get(reverse("merchant-invoice-detail", args=[invoice.pk])),
            "Catatan: - → Kirim lewat JNE")

    def test_numbers_without_a_document_are_reported(self):
        from apps.accounting.controls import invoice_numbering
        first, second, third = self.invoice(), self.invoice(), self.invoice()
        invoice_rules.void_by_person(second, reason="Salah input", actor=self.owner)
        self.assertEqual(invoice_numbering(self.store, self.today, {}).status, "ok")   # a void keeps its number
        Invoice.objects.filter(pk=third.pk).update(number=third.number + "X")   # as if it had disappeared
        check = invoice_numbering(self.store, self.today, {})
        self.assertEqual(check.status, "warn")
        self.assertEqual(check.items, [f"Invoice {self.today.year} no. {third.number[-6:]}"])
        self.assertTrue(first.number)

    def test_a_credit_note_is_voided_with_a_reason(self):
        from apps.tax import credit_notes
        from apps.tax.models import CreditNote
        invoice = self.invoice()
        note = credit_notes.create_credit_note(invoice, lines=self.lines(invoice), issued_on=self.today)
        url = reverse("merchant-credit-note-detail", args=[note.pk])
        self.assertContains(self.client.get(url), 'id="cn-void"')
        self.client.post(url, {"action": "void"})
        self.assertEqual(CreditNote.objects.get(pk=note.pk).status, "issued")
        self.client.post(url, {"action": "void", "reason": "Salah jumlah retur"})
        note.refresh_from_db()
        self.assertEqual((note.status, note.void_reason, note.voided_by), ("void", "Salah jumlah retur", self.owner))
        self.assertEqual(self.on_hand(self.kabel), 98)


class BackdateAndCustomerTests(Base):
    """Two more ERP controls: an invoice dated past the company's limit needs admin / manager / finance (and is
    logged); a Tempo sale is always on a customer's account (piutang per customer, credit limit)."""

    def setUp(self):
        super().setUp()
        from django.contrib.auth.models import User

        from apps.shops.models import StoreStaff
        self.store.lock_issued_invoices, self.store.invoice_backdate_days = True, 7
        self.store.save(update_fields=["lock_issued_invoices", "invoice_backdate_days"])
        self.clerk = User.objects.create_user("bd-clerk", password="x")
        StoreStaff.objects.create(store=self.store, user=self.clerk, role="ops")

    def post(self, user, *, days_ago=0, credit=True, customer=None, name="Budi", idem="bd"):
        self.client.force_login(user)
        return self.client.post(reverse("merchant-invoice-new"), {"idem": idem, "buyer_name": name,
            "customer_id": str(customer.pk) if customer else "",
            "issued_on": (self.today - timedelta(days=days_ago)).isoformat(),
            "payment_status": "credit" if credit else "paid", "channel": "manual",
            "product[]": [str(self.kabel.pk)], "description[]": [""], "qty[]": ["1"], "unit_price[]": ["100000"],
            "line_discount[]": [""], "unit[]": [""], "note[]": [""], "code[]": [""]}, follow=True)

    def test_the_void_dialog_of_a_sale_paid_at_issue_says_its_money_goes_too(self):
        self.post(self.owner, credit=False, customer=self.customer, idem="paid-void")
        invoice = Invoice.objects.get()
        self.assertEqual(invoice.status, Invoice.STATUS_PAID)
        page = self.client.get(reverse("merchant-invoice-detail", args=[invoice.pk]))
        self.assertContains(page, "lunas saat terbit")
        # Satu invoice: Enter in the customer search picks a customer and never submits the invoice.
        self.assertContains(self.client.get(reverse("merchant-invoice-new")), "pickWhenFound")

    def test_a_back_dated_invoice_needs_a_manager(self):
        response = self.post(self.clerk, days_ago=10, customer=self.customer)
        self.assertContains(response, "lebih dari batas 7 hari")
        self.assertFalse(Invoice.objects.exists())
        self.post(self.clerk, days_ago=7, customer=self.customer, idem="bd2")   # within the limit
        self.assertEqual(Invoice.objects.count(), 1)
        self.post(self.owner, days_ago=10, customer=self.customer, idem="bd3")   # the owner may, and it is logged
        late = Invoice.objects.get(issued_on=self.today - timedelta(days=10))
        self.assertTrue(AuditLog.objects.filter(action="invoice.backdated", object_id=str(late.pk),
            details__days="10").exists())
        rows = invoice_rules.audit_rows(self.store, self.today, self.today)
        self.assertEqual([(r["what"], r["number"]) for r in rows], [("Tanggal mundur", late.number)])

    def test_a_tempo_sale_is_on_a_customer_account(self):
        from apps.shops.models import Customer
        self.post(self.owner, name="budi")   # the existing customer, any case
        invoice = Invoice.objects.get()
        self.assertEqual(invoice.order.customer, self.customer)
        self.post(self.owner, name="Toko Baru Jaya", idem="c2")   # a new name becomes a customer
        newcomer = Customer.objects.get(store=self.store, name="Toko Baru Jaya")
        self.assertEqual(Invoice.objects.get(order__customer=newcomer).buyer_name, "Toko Baru Jaya")
        self.post(self.owner, name="Pembeli Tunai", credit=False, idem="c3")   # a cash sale stays unlinked
        self.assertFalse(Customer.objects.filter(store=self.store, name="Pembeli Tunai").exists())

    def test_a_refused_tempo_sale_leaves_no_customer_behind(self):
        from apps.shops.models import Customer
        self.post(self.clerk, days_ago=30, name="Orang Baru")
        self.assertFalse(Customer.objects.filter(store=self.store, name="Orang Baru").exists())

    def test_the_audit_page_and_the_rules_panel(self):
        self.client.force_login(self.owner)
        invoice = self.invoice()
        invoice_rules.void_by_person(invoice, reason="Salah pelanggan", actor=self.owner)
        page = self.client.get(reverse("merchant-invoice-audit"))
        self.assertContains(page, "Salah pelanggan")
        self.assertContains(page, invoice.number)
        csv_page = self.client.get(reverse("merchant-invoice-audit") + "?format=csv")
        self.assertIn("Salah pelanggan", csv_page.content.decode())
        style = reverse("merchant-invoice-style")
        self.client.post(style, {"action": "rules", "lock_issued_invoices": "1", "invoice_backdate_days": "14"})
        self.store.refresh_from_db()
        self.assertEqual(self.store.invoice_backdate_days, 14)
        self.client.post(style, {"action": "rules", "lock_issued_invoices": "1", "invoice_backdate_days": "abc"})
        self.store.refresh_from_db()
        self.assertEqual(self.store.invoice_backdate_days, 14)
        self.client.post(style, {"action": "rules", "lock_issued_invoices": "1", "invoice_backdate_days": ""})
        self.store.refresh_from_db()
        self.assertIsNone(self.store.invoice_backdate_days)
        self.assertContains(self.client.get(reverse("merchant-invoice-audit")), "Total: Rp222.000")


class SecondPersonTests(Base):
    """Approval before an invoice is issued, Setor PPN closing a masa for invoices, and a higher credit limit
    decided by a second person."""

    def setUp(self):
        super().setUp()
        from django.contrib.auth.models import User

        from apps.accounting.models import ApprovalPolicy
        from apps.shops.models import StoreStaff
        self.clerk = User.objects.create_user("sp-clerk", password="x")
        StoreStaff.objects.create(store=self.store, user=self.clerk, role="ops")
        self.finance = User.objects.create_user("sp-finance", password="x")
        StoreStaff.objects.create(store=self.store, user=self.finance, role="finance")
        ApprovalPolicy.objects.create(store=self.store, kind="invoice_issue", threshold=D(1_000_000), enabled=True)
        ApprovalPolicy.objects.create(store=self.store, kind="credit_limit", threshold=D(5_000_000), enabled=True)

    def post(self, qty, idem):
        self.client.force_login(self.clerk)
        return self.client.post(reverse("merchant-invoice-new"), {"idem": idem, "buyer_name": "Budi",
            "customer_id": str(self.customer.pk), "issued_on": self.today.isoformat(), "payment_status": "credit",
            "channel": "manual", "product[]": [str(self.kabel.pk)], "description[]": [""], "qty[]": [str(qty)],
            "unit_price[]": ["100000"], "line_discount[]": [""], "unit[]": [""], "note[]": [""], "code[]": [""]},
            follow=True)

    def test_a_large_invoice_waits_for_a_second_person(self):
        """20 x 100.000 + PPN = 2.220.000, above 1.000.000: no invoice, no number, no stock taken; a draft and an
        approval request. Finance approves: the invoice is issued as the clerk, number INV/…/000001."""
        from apps.accounting import approvals
        from apps.accounting.models import ApprovalRequest
        from apps.tax.models import InvoiceDraft
        self.post(2, "small")   # 222.000: below the threshold, issued at once
        self.assertEqual(Invoice.objects.count(), 1)
        response = self.post(20, "large")
        self.assertContains(response, "di atas batas persetujuan")
        self.assertEqual(Invoice.objects.count(), 1)
        self.assertEqual(self.on_hand(self.kabel), 98)
        draft = InvoiceDraft.objects.get()
        self.assertIn("Menunggu persetujuan", draft.error)
        request = ApprovalRequest.objects.get(kind="invoice_issue")
        self.assertEqual(request.amount, D(2_220_000))
        with self.assertRaises(approvals.ApprovalError):
            approvals.approve(request, self.clerk)   # never one's own
        approvals.approve(request, self.finance)
        invoice = Invoice.objects.exclude(total=D(222_000)).get()
        self.assertEqual((invoice.total, invoice.number[-6:]), (D(2_220_000), "000002"))
        self.assertEqual(self.on_hand(self.kabel), 78)
        self.assertFalse(InvoiceDraft.objects.exists())
        self.assertTrue(AuditLog.objects.filter(action="invoice.created", object_id=str(invoice.pk),
            actor=self.clerk, details__approved="True").exists())

    def test_a_rejected_invoice_stays_a_draft_saying_why(self):
        from apps.accounting import approvals
        from apps.accounting.models import ApprovalRequest
        from apps.tax.models import InvoiceDraft
        self.post(20, "large")
        approvals.reject(ApprovalRequest.objects.get(), self.finance, "Harga salah")
        self.assertEqual(InvoiceDraft.objects.get().error, "Ditolak: Harga salah")
        self.assertFalse(Invoice.objects.exists())

    def test_a_masa_with_ppn_deposited_is_closed_for_its_invoices(self):
        from apps.tax import spt
        self.store.lock_issued_invoices = False   # even where edits are allowed
        self.store.save(update_fields=["lock_issued_invoices"])
        invoice = self.invoice(days_ago=self.today.day + 1)   # last month's masa, deposited today
        spt.settle(self.store, invoice.issued_on.year, invoice.issued_on.month, date=self.today,
            bank_account=self.main, actor=self.owner)
        lines = invoice_lines(invoice)
        lines[0]["qty"] = 3
        with self.assertRaisesMessage(InvoiceError, "sudah disetor"):
            update_sales_invoice(invoice, buyer_name="Budi", issued_on=invoice.issued_on, due_date=invoice.due_date,
                notes="", lines=lines)
        with self.assertRaisesMessage(InvoiceError, "sudah disetor"):
            invoice_rules.void_by_person(invoice, reason="Salah harga", actor=self.owner)
        edited = update_sales_invoice(Invoice.objects.get(pk=invoice.pk), buyer_name="Budi",
            issued_on=invoice.issued_on, due_date=invoice.due_date, notes="catatan saja")   # no figures: fine
        self.assertEqual(edited.notes, "catatan saja")

    def test_a_higher_credit_limit_needs_a_second_person(self):
        from apps.accounting import approvals
        from apps.accounting.models import ApprovalRequest
        self.customer.credit_limit = D(1_000_000)
        self.customer.save(update_fields=["credit_limit"])
        url = reverse("merchant-customer-terms", args=[self.customer.pk])
        self.client.force_login(self.owner)
        self.client.post(url, {"credit_limit": "3000000", "payment_terms_days": "30"})   # under the threshold
        self.customer.refresh_from_db()
        self.assertEqual((self.customer.credit_limit, self.customer.payment_terms_days), (D(3_000_000), 30))
        row = AuditLog.objects.filter(action="customer.terms_updated").latest("created_at")
        self.assertIn("Batas kredit: 1.000.000 → 3.000.000", row.details["changes"])
        self.client.post(url, {"credit_limit": "10000000", "payment_terms_days": "45"})   # above: asked
        self.customer.refresh_from_db()
        self.assertEqual((self.customer.credit_limit, self.customer.payment_terms_days), (D(3_000_000), 45))
        approvals.approve(ApprovalRequest.objects.get(kind="credit_limit"), self.finance)
        self.customer.refresh_from_db()
        self.assertEqual(self.customer.credit_limit, D(10_000_000))
        self.client.force_login(self.owner)
        page = self.client.get(reverse("merchant-invoice-audit"))
        self.assertContains(page, "Batas kredit: 3.000.000 → 10.000.000")
        self.client.force_login(self.owner)
        self.client.post(url, {"credit_limit": "500000"})   # lowering never waits
        self.customer.refresh_from_db()
        self.assertEqual(self.customer.credit_limit, D(500_000))

    def draft(self, qty):
        from django.http import QueryDict

        from apps.tax import invoice_drafts
        post = QueryDict(mutable=True)
        post.update({"buyer_name": "Budi", "customer_id": str(self.customer.pk), "issued_on": self.today.isoformat(),
            "payment_status": "credit", "channel": "manual"})
        for key, value in (("product[]", str(self.kabel.pk)), ("description[]", ""), ("qty[]", str(qty)),
                ("unit_price[]", "100000"), ("line_discount[]", ""), ("unit[]", ""), ("note[]", ""), ("code[]", "")):
            post.setlist(key, [value])
        return invoice_drafts.save(self.store, post, actor=self.clerk)

    def test_terbitkan_from_the_draft_list_asks_for_the_large_one(self):
        from apps.accounting.models import ApprovalRequest
        from apps.tax.models import InvoiceDraft
        small, large = self.draft(2), self.draft(20)
        self.client.force_login(self.clerk)
        url = reverse("merchant-invoice-drafts")
        response = self.client.post(url, {"draft": [small.pk, large.pk]}, follow=True)
        self.assertContains(response, "diajukan di menu Persetujuan")
        self.assertEqual(Invoice.objects.count(), 1)   # the small one
        self.assertEqual(InvoiceDraft.objects.get().error, invoice_rules.WAITING)
        self.client.post(url, {"draft": [large.pk]})   # pressed again: still one request
        self.assertEqual(ApprovalRequest.objects.filter(kind="invoice_issue").count(), 1)

    def test_the_pdf_of_a_cancelled_invoice_says_so(self):
        import io

        from pypdf import PdfReader
        invoice = self.invoice()
        invoice_rules.void_by_person(invoice, reason="Salah pelanggan", actor=self.owner)
        self.client.force_login(self.owner)
        pdf = self.client.get(reverse("merchant-invoice-pdf", args=[invoice.pk]))
        text = " ".join(" ".join(page.extract_text() for page in PdfReader(io.BytesIO(pdf.content)).pages).split())
        self.assertIn("DIBATALKAN", text)
        self.assertIn("Salah pelanggan", text)
        self.assertIn("Tidak berlaku sebagai tagihan", text)
