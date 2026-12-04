"""Laporan keuangan lengkap (accounting/full_statements.py): the listed-company layout of a year's statements, notes
and the internal review. Worked example: Saldo awal 31/12/2024 with BCA Rp100.000.000 and a car (cost Rp120.000.000,
accumulated Rp30.000.000); in 2025 a sale Rp11.000.000 incl. PPN paid in March, a credit sale Rp5.550.000 incl. PPN, and a
12-month loan of Rp24.000.000 from 1 Jul 2025 (six installments still due after 31 Dec: all current)."""
import datetime as dt
from decimal import Decimal

from django.test import Client, TestCase
from django.urls import reverse

from apps.accounting import assets, full_statements, loans
from apps.accounting.bank import add_bank_account
from apps.accounting.ledger import RECEIVABLE, SALES, VAT, post_entry
from apps.accounting.opening import post_opening
from apps.shops.provisioning import install

D = Decimal


class FullStatementsTests(TestCase):
    def setUp(self):
        done = install(store_name="PT Lengkap", slug="pt-lengkap", owner_name="Pemilik", owner_phone="081200000078",
            legal_name="PT Lengkap Niaga", npwp="0123456789012345", is_pkp=True)
        self.store, self.owner = done["store"], done["owner"]
        self.bca = add_bank_account(self.store, name="Bank BCA", kind="bank")
        post_opening(self.store, date=dt.date(2024, 12, 31), banks={self.bca: 100_000_000},
            lines={"1600": 120_000_000, "1690": -30_000_000})
        assets.register_opening(self.store, name="Mobil", acquired_on=dt.date(2023, 1, 1), cost=120_000_000,
            accumulated_depreciation=30_000_000, useful_life_months=48)
        bank = self.bca.account.code
        post_entry(self.store, date=dt.date(2025, 3, 1), memo="jual", source=("t", "s1"),
            amounts={RECEIVABLE: 11_000_000, SALES: -10_000_000, VAT: -1_000_000})
        post_entry(self.store, date=dt.date(2025, 3, 5), memo="lunas", source=("t", "p1"),
            amounts={bank: 11_000_000, RECEIVABLE: -11_000_000})
        loans.create_loan(self.store, lender="Bank BCA", principal=24_000_000, annual_rate=0, term_months=12,
            start_date=dt.date(2025, 7, 1), received_into_code=bank, method="flat")

    def test_statements_tie_and_split_the_loan(self):
        p = full_statements.build(self.store, 2025)
        self.assertTrue(p["balanced"])
        self.assertEqual(p["entity"], "PT Lengkap Niaga")
        self.assertFalse(p["has_prev"])                       # 2024 holds only the Saldo awal
        f = p["now"]["figures"]
        self.assertEqual(f["fixed"], D(90_000_000) - p["assets"]["totals"]["charge"])
        self.assertEqual(f["loans_current"] + f["loans_noncurrent"], p["now"]["loans_booked"])
        self.assertEqual(p["now"]["loans_booked"], D(24_000_000))
        self.assertEqual(p["cash"]["difference"], 0)
        groups = p["cash"]["groups"]
        self.assertEqual(groups["loans_in"], D(24_000_000))
        self.assertEqual(groups["customers"], D(11_000_000))
        self.assertTrue(all(t["ok"] for t in p["review"]["ties"]), p["review"]["ties"])
        self.assertEqual(p["pl"]["figures"]["revenue"], D(10_000_000))
        self.assertEqual(p["equity"]["end"]["total"], p["now"]["total"]["equity"])

    def test_receivables_are_aged_as_at_year_end(self):
        post_entry(self.store, date=dt.date(2025, 12, 1), memo="kredit", source=("t", "s2"),
            amounts={RECEIVABLE: 5_550_000, SALES: -5_000_000, VAT: -550_000})
        p = full_statements.build(self.store, 2025)
        tie = next(t for t in p["review"]["ties"] if t["label"].startswith("Piutang usaha"))
        self.assertEqual(tie["book"], D(5_550_000))         # a raw entry has no invoice behind it: the tie says so
        self.assertFalse(tie["ok"])

    def test_page_and_pdf(self):
        client = Client()
        client.force_login(self.owner)
        url = reverse("merchant-full-statements")
        page = client.get(f"{url}?year=2025")
        self.assertContains(page, "DRAFT · BELUM DIAUDIT")
        self.assertContains(page, "LAPORAN POSISI KEUANGAN")
        self.assertContains(page, "Bukan opini auditor")
        self.assertContains(page, "Kantor Akuntan Publik")
        self.assertContains(client.get(f"{url}?year=2025&kerangka=sak"), "PSAK 201 Penyajian Laporan Keuangan")
        pdf = client.get(f"{url}?year=2025&format=pdf")
        self.assertEqual(pdf["Content-Type"], "application/pdf")
        self.assertTrue(pdf.content.startswith(b"%PDF"))
