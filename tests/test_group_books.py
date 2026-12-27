"""Grup perusahaan: one document books both companies (loan, repayment, shared cost, service, capital, dividend), and
the accounts of a group are kept the same."""
from datetime import date, timedelta
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounting import bank, controls, group_accounts, intercompany_entries
from apps.accounting.ledger import account_balances, live_entry, post_everything
from apps.accounting.models import (
    Account,
    ApprovalPolicy,
    ApprovalRequest,
    BankStatementLine,
    GroupMember,
    IntercompanyEntry,
    JournalEntry,
    JournalLine,
)
from apps.shops.models import AuditLog, Organization, Store, StoreStaff

D = Decimal
E = IntercompanyEntry


def balances(store):
    return {a.code: a.balance for a in account_balances(store) if a.balance}


class GroupBase(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user("grup-owner", password="x")
        self.org = Organization.objects.create(name="Grup", slug="grup-x", owner=self.owner)
        self.induk = Store.objects.create(owner=self.owner, organization=self.org, name="PT Induk", slug="induk")
        self.anak = Store.objects.create(owner=self.owner, organization=self.org, name="PT Anak", slug="anak")
        for store in (self.induk, self.anak):
            bank.bank_accounts(store)
        self.today = timezone.localdate()

    def entry(self, kind, amount, *, frm=None, to=None, day=None, from_code="1100", to_code="1100", **kwargs):
        return intercompany_entries.create(frm or self.induk, to or self.anak, kind=kind, entry_date=day or self.today,
            amount=D(amount), description="uji", from_code=from_code, to_code=to_code, actor=self.owner, **kwargs)

    def own(self, percent=100, since=date(2026, 1, 1), **kwargs):
        return GroupMember.objects.create(store=self.anak, parent=self.induk, percent=percent, since=since, **kwargs)


class TwoBooksTests(GroupBase):
    def test_a_loan_and_its_repayment_worked_example(self):
        self.entry(E.LOAN, 50_000_000)
        self.assertEqual(balances(self.induk), {"1260": D(50_000_000), "1100": D(-50_000_000)})
        self.assertEqual(balances(self.anak), {"1100": D(50_000_000), "2360": D(50_000_000)})
        self.entry(E.REPAY, 20_000_000, frm=self.anak, to=self.induk)
        self.assertEqual(balances(self.induk)["1260"], D(30_000_000))
        self.assertEqual(balances(self.anak)["2360"], D(30_000_000))
        self.assertEqual(intercompany_entries.pair_balance(self.induk, self.anak), D(30_000_000))
        self.assertEqual(intercompany_entries.pair_balance(self.anak, self.induk), D(-30_000_000))
        self.assertEqual(controls.intercompany_tie(self.induk, self.today, {}).status, controls.OK)
        with self.assertRaisesMessage(intercompany_entries.EntryError, "30.000.000"):
            self.entry(E.REPAY, 30_000_001, frm=self.anak, to=self.induk)

    def test_cost_service_capital_and_dividend(self):
        self.entry(E.COST, 4_000_000, from_code="6300", to_code="6300")       # Induk paid Anak's rent
        self.assertEqual((balances(self.induk)["6300"], balances(self.anak)["6300"]), (D(-4_000_000), D(4_000_000)))
        self.entry(E.SERVICE, 1_000_000, from_code="", to_code="6300")
        self.assertEqual(balances(self.induk)["7160"], D(1_000_000))
        self.assertEqual(balances(self.anak)["2360"], D(5_000_000))
        with self.assertRaisesMessage(intercompany_entries.EntryError, "Struktur grup"):
            self.entry(E.CAPITAL, 10_000_000)
        self.own()
        self.entry(E.CAPITAL, 10_000_000)
        self.entry(E.DIVIDEND, 2_000_000, frm=self.anak, to=self.induk)
        self.assertEqual((balances(self.induk)["1650"], balances(self.induk)["7150"]), (D(10_000_000), D(2_000_000)))
        self.assertEqual((balances(self.anak)["3100"], balances(self.anak)["3300"]), (D(10_000_000), D(-2_000_000)))

    def test_refusals_leave_nothing_in_either_book(self):
        outside = Store.objects.create(owner=self.owner, name="Luar", slug="luar")
        future = self.today + timedelta(days=1)
        for change in ({"to": outside}, {"to": self.induk}, {"from_code": "4100"}, {"to_code": "9999"}, {"day": future}):
            with self.assertRaises(intercompany_entries.EntryError):
                self.entry(E.LOAN, 1_000, **change)
        with self.assertRaises(intercompany_entries.EntryError):
            self.entry(E.COST, 1_000, from_code="1100", to_code="6300")
        from apps.accounting.models import LedgerLock
        LedgerLock.objects.create(store=self.anak, locked_through=self.today)       # only one side is closed
        with self.assertRaises(intercompany_entries.EntryError):
            self.entry(E.LOAN, 1_000)
        self.assertEqual((E.objects.count(), JournalEntry.objects.count()), (0, 0))

    def test_void_reverses_both_unless_the_bank_line_is_matched(self):
        entry = self.entry(E.LOAN, 1_000_000)
        account = bank.bank_accounts(self.anak)[0]
        line = JournalLine.objects.get(entry=live_entry(self.anak, "ic_entry", entry.pk), account__code="1100")
        matched = BankStatementLine.objects.create(store=self.anak, bank_account=account, date=self.today,
            description="masuk", amount=D(1_000_000), status="matched", matched_line=line)
        with self.assertRaisesMessage(intercompany_entries.EntryError, "mutasi bank"):
            intercompany_entries.void(entry, reason="salah jumlah", actor=self.owner)
        matched.delete()
        with self.assertRaises(intercompany_entries.EntryError):
            intercompany_entries.void(entry, reason="x", actor=self.owner)
        intercompany_entries.void(entry, reason="salah jumlah", actor=self.owner)
        self.assertEqual((balances(self.induk), balances(self.anak)), ({}, {}))
        with self.assertRaises(intercompany_entries.EntryError):
            intercompany_entries.void(entry, reason="salah jumlah", actor=self.owner)
        post_everything()                                       # a voided one is never booked again
        self.assertEqual((balances(self.induk), balances(self.anak)), ({}, {}))

    def test_the_worker_completes_a_side_that_is_missing(self):
        entry = self.entry(E.LOAN, 1_000_000)
        JournalEntry.objects.filter(store=self.anak, source_type="ic_entry").delete()
        self.assertEqual(intercompany_entries.post_unposted_entries(), 1)
        self.assertEqual(balances(self.anak)["2360"], D(1_000_000))
        self.assertEqual(intercompany_entries.post_unposted_entries(), 0)
        self.assertEqual(JournalEntry.objects.filter(source_type="ic_entry", source_id=str(entry.pk)).count(), 2)

    def test_above_the_threshold_a_second_person_approves(self):
        from apps.accounting import approvals
        boss = User.objects.create_user("boss")
        StoreStaff.objects.create(store=self.induk, user=boss, role="finance")       # not in PT Anak at all
        ApprovalPolicy.objects.create(store=self.induk, kind="intercompany", threshold=1_000, enabled=True)
        waiting = self.entry(E.LOAN, 5_000)
        self.assertIsInstance(waiting, ApprovalRequest)
        self.assertEqual(E.objects.count(), 0)
        approvals.approve(waiting, boss)
        self.assertEqual(E.objects.get().created_by, self.owner)
        self.assertEqual(balances(self.anak)["2360"], D(5_000))


class PagesTests(GroupBase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.owner)
        self.q = f"?store={self.induk.pk}"

    def form(self, **change):
        return {"kind": "loan", "arah": "out", "other": self.anak.pk, "entry_date": self.today.isoformat(),
            "amount": "50.000.000", "description": "Modal kerja", "mine_bank": "1100", "theirs_bank": "1100",
            "idem": "k1", **change}

    def test_the_form_books_once_and_shows_in_both_companies(self):
        url = reverse("merchant-ic-entry-new") + self.q
        self.assertContains(self.client.get(url), "PT Anak")
        self.client.post(url, self.form())
        self.client.post(url, self.form())
        entry = E.objects.get()
        self.assertEqual((entry.amount, entry.from_store, entry.to_store), (D(50_000_000), self.induk, self.anak))
        self.assertEqual(AuditLog.objects.filter(action="intercompany.entry_created").count(), 2)      # one per company
        for store in (self.induk, self.anak):
            page = self.client.get(reverse("merchant-ic-entry", args=[entry.pk]) + f"?store={store.pk}")
            self.assertContains(page, entry.number)
            self.assertContains(self.client.get(reverse("merchant-ic-entries") + f"?store={store.pk}"), entry.number)
        self.client.post(reverse("merchant-ic-entry", args=[entry.pk]) + self.q, {"reason": "salah perusahaan"})
        entry.refresh_from_db()
        self.assertIsNotNone(entry.voided_at)

    def test_the_other_direction(self):
        self.entry(E.LOAN, 1_000_000)
        self.client.post(reverse("merchant-ic-entry-new") + self.q, self.form(kind="repay", arah="in", amount="400.000"))
        entry = E.objects.get(kind="repay")
        self.assertEqual((entry.from_store, entry.to_store), (self.anak, self.induk))

    def test_a_refused_form_keeps_what_was_typed(self):
        page = self.client.post(reverse("merchant-ic-entry-new") + self.q, self.form(kind="repay", amount="9.000"))
        self.assertContains(page, "Modal kerja")
        self.assertContains(page, "Melebihi utang")

    def test_only_an_admin_of_both_and_only_the_two_companies(self):
        entry = self.entry(E.LOAN, 1_000_000)
        half = User.objects.create_user("separuh")
        StoreStaff.objects.create(store=self.induk, user=half, role="admin")
        self.client.force_login(half)
        self.client.post(reverse("merchant-ic-entry-new") + self.q, self.form(amount="7.000"))
        self.client.post(reverse("merchant-ic-entry", args=[entry.pk]) + self.q, {"reason": "bukan haknya"})
        entry.refresh_from_db()
        self.assertEqual((E.objects.count(), entry.voided_at), (1, None))
        third = Store.objects.create(owner=self.owner, organization=self.org, name="PT Tiga", slug="tiga")
        StoreStaff.objects.create(store=third, user=half, role="admin")
        self.assertEqual(self.client.get(reverse("merchant-ic-entry", args=[entry.pk]) + f"?store={third.pk}").status_code,
            404)


class SharedAccountsTests(GroupBase):
    def add(self, store, code, name, kind="expense"):
        return Account.objects.create(store=store, code=code, name=name, type=kind)

    def test_missing_and_different_accounts_are_found_and_made_the_same(self):
        stores = [self.anak, self.induk]
        self.assertEqual(group_accounts.compare(stores), [])                # both start on the standard chart
        self.add(self.induk, "6810", "Biaya sertifikasi")
        self.add(self.induk, "6811", "Biaya desain")
        self.add(self.anak, "6811", "Biaya foto")
        rows = {r["code"]: r for r in group_accounts.compare(stores)}
        self.assertTrue(rows["6810"]["missing"])
        self.assertEqual([r["code"] for r in group_accounts.conflicts(stores)], ["6811"])
        group_accounts.share("6810", self.induk, [self.anak])
        group_accounts.share("6811", self.induk, [self.anak])
        self.assertEqual(group_accounts.conflicts(stores), [])
        self.assertEqual(self.anak.ledger_accounts.get(code="6811").name, "Biaya desain")

    def test_a_used_account_never_changes_its_type(self):
        from apps.accounting.ledger import post_journal
        self.add(self.induk, "6812", "Titipan", "liability")
        self.add(self.anak, "6812", "Titipan", "expense")
        post_journal(self.anak, date=self.today, memo="x", lines=[("6812", 10, 0), ("3100", 0, 10)])
        with self.assertRaises(group_accounts.SharedAccountError):
            group_accounts.share("6812", self.induk, [self.anak])
        self.assertEqual(self.anak.ledger_accounts.get(code="6812").type, "expense")

    def test_the_page_shares_one_and_a_new_account_goes_everywhere(self):
        self.add(self.induk, "6810", "Biaya sertifikasi")
        self.client.force_login(self.owner)
        q = f"?store={self.induk.pk}"
        self.assertContains(self.client.get(reverse("merchant-group-accounts") + q), "Biaya sertifikasi")
        self.client.post(reverse("merchant-group-accounts") + q, {"code": "6810", "source": self.induk.pk})
        self.assertTrue(self.anak.ledger_accounts.filter(code="6810").exists())
        self.client.post(reverse("merchant-chart-of-accounts") + q, {"code": "6820", "name": "Biaya pameran",
            "type": "expense", "group": "1"})
        self.assertEqual(Account.objects.filter(code="6820", name="Biaya pameran").count(), 2)
