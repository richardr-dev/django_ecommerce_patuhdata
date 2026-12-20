"""Mesin rekonsiliasi bank (``accounting/recon_engine.py``): one bank line for several ledger lines, for open
invoices or bills not yet paid in the books, and for a saved rule.

Worked example (PT Sales, PKP 11%, every invoice 1 kabel = 111.000):
* Budi transfers 222.000 "TRF INV/..0001 INV/..0002": one receipt pays both invoices, matched in one step.
* Budi transfers 150.000 quoting invoice 3: it is paid (111.000) and 39.000 becomes his credit (2400).
* Two receipts already recorded (50.000 + 70.000) arrive as one deposit of 120.000: matched as a group.
* A supplier bill of 300.000 is paid by a bank line "BAYAR FKT-778": paid and matched.
* Budi pays an invoice of 111.000 with 109.000 (PPh 23 2% of 100.000 held back): settled, 2.000 to 1520.
* Budi's bank takes 6.500: 104.500 quoting the invoice settles it, 6.500 to 8100 biaya bank.
* We pay a 300.000 bill and the bank takes 6.500 on top: one line of −306.500, bill paid, fee to 8100.
* "BIAYA ADMIN" -6.500 every month: the first is booked to 8100 with "Ingat", the next books itself.
"""
from datetime import timedelta
from decimal import Decimal as D

from django.urls import reverse
from test_sales_docs import Base, balance

from apps.accounting import bank, recon_engine
from apps.accounting.ledger import CUSTOMER_CREDIT, RECEIVABLE
from apps.accounting.models import BankRule, BankStatementLine, Bill, CashTransaction, Supplier
from apps.accounting.payables import create_bill
from apps.tax import receipts
from apps.tax.models import Invoice


class ReconEngineTests(Base):
    def setUp(self):
        super().setUp()
        self.n = 0

    def line(self, amount, text="TRF", day=None, reference=""):
        self.n += 1
        return BankStatementLine.objects.create(store=self.store, bank_account=self.main, date=day or self.today,
            description=text, reference=reference, amount=D(amount), import_key=f"k{self.n}")

    def bill(self, number="FKT-778", total=300_000):
        supplier, _ = Supplier.objects.get_or_create(store=self.store, name="PT Pemasok")
        return create_bill(self.store, supplier=supplier, number=number, bill_date=self.today,
            due_date=self.today + timedelta(days=30), category="6300",
            lines=[{"description": "Sewa", "qty": 1, "unit_price": D(total)}])

    def test_a_transfer_quoting_two_invoices_pays_both_in_one_step(self):
        one, two = self.invoice(kabel=1), self.invoice(kabel=1)
        line = self.line(222_000, f"TRF DARI BUDI {one.number} {two.number}")
        found = recon_engine.invoice_candidates(line, recon_engine.open_invoices(self.store))
        self.assertTrue(found[0]["quoted"] and found[0]["exact"])
        self.assertEqual({d.pk for d in found[0]["docs"]}, {one.pk, two.pk})

        done = recon_engine.auto_reconcile(self.main, actor=self.owner)

        self.assertEqual(done["invoices"], 1)
        line.refresh_from_db()
        self.assertEqual(line.status, "matched")
        self.assertEqual(line.extra_lines.count(), 1)  # two payment lines: first + one extra
        for invoice in (one, two):
            invoice.refresh_from_db()
            self.assertEqual(invoice.status, Invoice.STATUS_PAID)
        self.assertEqual(balance(self.store, RECEIVABLE), 0)
        self.assertEqual(bank.open_ledger_lines(self.main).count(), 0)
        # A grouped payment counts as bank-matched: its receipt cannot be voided until unmatched.
        receipt = one.payments.get().receipt
        with self.assertRaisesMessage(receipts.ReceiptError, "dicocokkan"):
            receipts.void_receipt(receipt, actor=self.owner)
        bank.unmatch_line(line)
        self.assertEqual(bank.open_ledger_lines(self.main).count(), 2)

    def test_more_than_owed_leaves_the_rest_as_customer_credit(self):
        invoice = self.invoice(kabel=1)
        line = self.line(150_000, f"Transfer {invoice.number}")
        candidate = recon_engine.invoice_candidates(line, recon_engine.open_invoices(self.store))[0]
        self.assertEqual(candidate["rest"], D(39_000))
        self.assertEqual(recon_engine.auto_reconcile(self.main, actor=self.owner)["invoices"], 0)  # not exact
        recon_engine.receive(line, candidate["docs"], actor=self.owner)
        line.refresh_from_db()
        self.assertEqual(line.status, "matched")
        self.assertEqual(balance(self.store, CUSTOMER_CREDIT), D(39_000))
        self.assertEqual(receipts.credit_balance(self.store, self.customer, "Budi"), D(39_000))

    def test_two_invoices_of_one_buyer_adding_up_are_offered_without_a_number(self):
        one, two = self.invoice(kabel=1), self.invoice(kabel=2)
        line = self.line(333_000, "SETORAN TUNAI")
        found = recon_engine.invoice_candidates(line, recon_engine.open_invoices(self.store))
        self.assertEqual({d.pk for d in found[0]["docs"]}, {one.pk, two.pk})
        self.assertFalse(found[0]["quoted"])
        self.assertEqual(recon_engine.auto_reconcile(self.main, actor=self.owner)["invoices"], 0)

    def test_one_deposit_for_two_recorded_receipts_is_a_group(self):
        for amount in (50_000, 70_000):
            bank.record_cash_transaction(self.store, kind=CashTransaction.RECEIVE, bank_account=self.main,
                date=self.today, lines=[("7200", "Masuk", D(amount))])
        bank.record_cash_transaction(self.store, kind=CashTransaction.RECEIVE, bank_account=self.main,
            date=self.today, lines=[("7200", "Lain", D(90_000))])
        line = self.line(120_000, "SETORAN")
        groups = recon_engine.ledger_groups(line)
        self.assertEqual(sorted(j.debit for j in groups[0]), [D(50_000), D(70_000)])
        bank.match_group(line, groups[0], actor=self.owner)
        self.assertEqual(bank.open_ledger_lines(self.main).count(), 1)
        with self.assertRaisesMessage(bank.BankError, "sudah dicocokkan"):
            bank.match_group(self.line(120_000), groups[0], actor=self.owner)
        other = self.line(100_000)
        with self.assertRaisesMessage(bank.BankError, "berbeda"):
            bank.match_group(other, list(bank.open_ledger_lines(self.main)) + groups[0][:1], actor=self.owner)

    def test_a_bill_quoted_on_the_bank_line_is_paid_and_matched(self):
        bill = self.bill()
        line = self.line(-300_000, "BAYAR FKT-778 PT PEMASOK")
        self.assertEqual(recon_engine.auto_reconcile(self.main, actor=self.owner)["bills"], 1)
        bill.refresh_from_db()
        line.refresh_from_db()
        self.assertEqual((bill.status, line.status), (Bill.STATUS_PAID, "matched"))
        with self.assertRaisesMessage(bank.BankError, "lebih besar"):
            recon_engine.pay(self.line(-400_000), [self.bill(number="FKT-9")], actor=self.owner)

    def test_a_recorded_payment_of_the_same_amount_is_never_paid_twice(self):
        invoice = self.invoice(kabel=1)
        receipts.receive_payment(self.store, customer=self.customer, buyer_name="Budi", date=self.today,
            amount=D(50_000), method="transfer", allocations=[], bank_account=self.main, actor=self.owner)
        self.invoice(kabel=1)
        line = self.line(111_000, f"TRF {invoice.number}")
        bank.record_cash_transaction(self.store, kind=CashTransaction.RECEIVE, bank_account=self.main,
            date=self.today, lines=[("7200", "Sama", D(111_000))])
        done = recon_engine.auto_reconcile(self.main, actor=self.owner)
        self.assertEqual(done["ledger"], 1)  # the unique ledger pair wins; the invoice stays open
        invoice.refresh_from_db()
        self.assertEqual(invoice.status, Invoice.STATUS_ISSUED)
        line.refresh_from_db()
        self.assertEqual(line.status, "matched")

    def test_rules_book_the_next_admin_fee(self):
        first = self.line(-6_500, "BIAYA ADMIN BULANAN")
        self.client.force_login(self.owner)
        url = reverse("merchant-bank-account", args=[self.main.pk])
        self.client.post(url, {"action": "create", "line": first.pk, "account": "8100",
            "description": "Biaya admin bank", "save_rule": "1", "rule_words": "biaya admin"})
        first.refresh_from_db()
        self.assertEqual(first.status, "matched")
        rule = BankRule.objects.get(store=self.store)
        self.assertEqual((rule.words, rule.account_code, rule.direction), ("biaya admin", "8100", BankRule.OUT))
        nxt = self.line(-6_500, "Biaya Admin Bulanan", day=self.today + timedelta(days=30))
        self.assertEqual(recon_engine.auto_reconcile(self.main, actor=self.owner)["rules"], 1)
        nxt.refresh_from_db()
        self.assertEqual(nxt.status, "matched")
        self.assertEqual(balance(self.store, "8100"), D(13_000))
        # A rule never books to a control account or a money account.
        with self.assertRaises(bank.BankError):
            recon_engine.save_rule(self.store, words="tagihan", account_code="2300")
        with self.assertRaises(bank.BankError):
            recon_engine.save_rule(self.store, words="tarik", account_code=self.main.account.code)

    def test_the_page_offers_invoices_groups_and_rules_and_acts_on_them(self):
        invoice = self.invoice(kabel=1)
        line = self.line(111_000, f"TRF {invoice.number}")
        self.client.force_login(self.owner)
        url = reverse("merchant-bank-account", args=[self.main.pk])
        page = self.client.get(url).content.decode()
        self.assertIn("Terima & cocokkan", page)
        self.assertIn(invoice.number, page)
        self.client.post(url, {"action": "receive", "line": line.pk, "doc": [invoice.pk]})
        invoice.refresh_from_db()
        self.assertEqual(invoice.status, Invoice.STATUS_PAID)
        # Pressing again (double submit) changes nothing.
        self.client.post(url, {"action": "receive", "line": line.pk, "doc": [invoice.pk]})
        self.assertEqual(invoice.payments.count(), 1)
        self.client.post(url, {"action": "rule_save", "tab": "rules", "words": "bunga", "direction": "in",
            "account": "7100", "auto": "1"})
        self.assertContains(self.client.get(url + "?tab=rules"), "bunga")


    def test_pph_held_back_by_the_buyer_settles_the_invoice(self):
        invoice = self.invoice(kabel=1)  # 100.000 + PPN 11.000
        line = self.line(109_000, "TRANSFER PT BUDI")
        found = recon_engine.invoice_candidates(line, recon_engine.open_invoices(self.store))
        pph = next(c for c in found if c["withheld"])
        self.assertEqual((pph["withheld"], pph["exact"]), (D(2_000), True))
        self.assertIn("PPh 23 2%", pph["why"])
        self.assertEqual(recon_engine.auto_reconcile(self.main, actor=self.owner)["invoices"], 0)  # a person decides
        self.client.force_login(self.owner)
        self.client.post(reverse("merchant-bank-account", args=[self.main.pk]),
            {"action": "receive", "line": line.pk, "doc": [invoice.pk], "withheld": "2000.00"})
        invoice.refresh_from_db()
        line.refresh_from_db()
        self.assertEqual((invoice.status, line.status), (Invoice.STATUS_PAID, "matched"))
        self.assertEqual(balance(self.store, "1520"), D(2_000))
        self.assertEqual(balance(self.store, RECEIVABLE), 0)

    def test_a_transfer_fee_on_a_quoted_invoice_goes_to_bank_charges(self):
        invoice = self.invoice(kabel=1)
        line = self.line(104_500, f"TRF {invoice.number}")
        fee = next(c for c in recon_engine.invoice_candidates(line, recon_engine.open_invoices(self.store))
            if c["fee"])
        self.assertEqual(fee["fee"], D(6_500))
        recon_engine.receive(line, fee["docs"], fee=fee["fee"], actor=self.owner)
        invoice.refresh_from_db()
        line.refresh_from_db()
        self.assertEqual((invoice.status, line.status), (Invoice.STATUS_PAID, "matched"))
        self.assertEqual(balance(self.store, "8100"), D(6_500))
        self.assertEqual(balance(self.store, self.main.account.code), D(104_500))
        # A gap the figures do not explain is refused, nothing saved.
        other = self.invoice(kabel=1)
        with self.assertRaisesMessage(bank.BankError, "harus sama"):
            recon_engine.receive(self.line(100_000, other.number), [other], fee=D(6_500), actor=self.owner)
        other.refresh_from_db()
        self.assertEqual(other.status, Invoice.STATUS_ISSUED)

    def test_the_bank_fee_on_a_bill_payment(self):
        bill = self.bill()
        line = self.line(-306_500, "BAYAR FKT-778")
        found = recon_engine.bill_candidates(line, recon_engine.open_bills(self.store))
        self.assertEqual(found[0]["fee"], D(6_500))
        recon_engine.pay(line, found[0]["docs"], fee=found[0]["fee"], actor=self.owner)
        bill.refresh_from_db()
        line.refresh_from_db()
        self.assertEqual((bill.status, line.status), (Bill.STATUS_PAID, "matched"))
        self.assertEqual(balance(self.store, "8100"), D(6_500))


class ReconCenterTests(Base):
    def setUp(self):
        super().setUp()
        self.n = 0

    line = ReconEngineTests.line

    def test_the_center_explains_the_bank_balance_and_scores(self):
        from apps.accounting import recon_center
        bank.record_cash_transaction(self.store, kind=CashTransaction.RECEIVE, bank_account=self.main,
            date=self.today, lines=[("7200", "Masuk", D(100_000))])
        matched = self.line(100_000, "MASUK")
        bank.auto_match(self.main)
        matched.refresh_from_db()
        self.assertEqual(matched.status, "matched")
        # The bank shows 140.000 after an unbooked 40.000: explained by the unmatched line, so 0 is left.
        waiting = self.line(40_000, "BUNGA")
        BankStatementLine.objects.filter(pk=waiting.pk).update(balance=D(140_000))
        row = next(a for a in recon_center.build(self.store)["accounts"] if a.account == self.main)
        self.assertEqual((row.unmatched_count, row.unexplained, row.pct), (1, D(0), 50))
        # A bank balance no line explains is a real difference.
        BankStatementLine.objects.filter(pk=waiting.pk).update(balance=D(150_000))
        data = recon_center.build(self.store)
        row = next(a for a in data["accounts"] if a.account == self.main)
        self.assertEqual((row.unexplained, row.status), (D(10_000), "fail"))
        self.assertTrue(data["checks"])
        self.client.force_login(self.owner)
        page = self.client.get(reverse("merchant-recon-center"))
        self.assertContains(page, "Selisih belum terjelaskan")
        self.assertContains(page, "Skor rekonsiliasi")

    def test_a_missing_statement_line_breaks_the_running_balance(self):
        from apps.accounting import recon_center
        for amount, running in ((100_000, 100_000), (-20_000, 80_000), (50_000, 160_000)):  # +30.000 is missing
            line = self.line(amount)
            BankStatementLine.objects.filter(pk=line.pk).update(balance=D(running))
        breaks = recon_center.running_breaks(self.main)
        self.assertEqual([(b["expected"], b["gap"]) for b in breaks], [(D(130_000), D(30_000))])
        row = next(a for a in recon_center.build(self.store)["accounts"] if a.account == self.main)
        self.assertEqual(row.status, "fail")
        self.assertIn("putus di 1 tempat", " ".join(row.notes))

    def test_beranda_says_when_the_running_balance_breaks(self):
        from apps.accounting.todo import todo_items
        for amount, running in ((100_000, 100_000), (50_000, 160_000)):
            line = self.line(amount)
            BankStatementLine.objects.filter(pk=line.pk).update(balance=D(running))
        labels = [item["label"] for item in todo_items(self.store, self.today)]
        self.assertTrue(any("saldo mutasi bank yang putus" in label for label in labels))


class ExcelStatementTests(Base):
    def test_an_excel_statement_with_title_rows_and_real_dates_is_read(self):
        import io
        from datetime import datetime

        from openpyxl import Workbook
        book = Workbook()
        sheet = book.active
        sheet.append(["Mutasi Rekening"])
        sheet.append(["No. Rekening", "1234567890"])
        sheet.append([])
        sheet.append(["Tanggal", "Keterangan", "Debet (IDR)", "Kredit (IDR)", "Saldo (IDR)"])
        sheet.append([datetime(2026, 12, 1, 9, 30), "TRF DARI BUDI", None, 111000.0, 1111000.0])
        sheet.append([datetime(2026, 12, 2), "BIAYA ADMIN", 6500, None, 1104500.5])
        sheet.append(["Saldo akhir", None, None, None, 1104500.5])
        buffer = io.BytesIO()
        book.save(buffer)
        rows, skipped = bank.parse_statement(buffer.getvalue())
        self.assertEqual([(r["date"].isoformat(), r["amount"], r["balance"]) for r in rows],
            [("2026-12-01", D(111000), D(1111000)), ("2026-12-02", D(-6500), D("1104500.50"))])
        self.assertEqual(skipped, 1)
        with self.assertRaisesMessage(bank.BankError, ".xls"):
            bank.parse_statement(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"0" * 50)
