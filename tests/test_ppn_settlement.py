"""Setor PPN (tax/spt.settle) and the year-end reports, found by keeping a full year the way an accountant would.

Worked example: January keluaran Rp12.886.500, masukan Rp6.875.000 → kurang bayar Rp6.011.500, settled on 28 Feb from
BCA. February keluaran Rp1.000.000, masukan Rp3.000.000 → lebih bayar Rp2.000.000, kept in PPN masukan; March keluaran
Rp5.000.000, masukan Rp1.000.000 uses it → kurang bayar Rp2.000.000. Recording a settlement never changes the masa it is
recorded in (before, SPT Februari read Rp181.500 once January's deposit was booked in February)."""
import datetime as dt
from decimal import Decimal

from django.test import Client, TestCase
from django.urls import reverse

from apps.accounting import closing, controls, exports, reports
from apps.accounting.bank import add_bank_account
from apps.accounting.ledger import CASH, INPUT_VAT, SALES, VAT, account_balances, post_entry
from apps.accounting.opening import post_opening
from apps.shops.provisioning import install
from apps.tax import spt

D = Decimal


class Base(TestCase):
    def setUp(self):
        done = install(store_name="PT Setor", slug="pt-setor", owner_name="Pemilik", owner_phone="081200000077",
            legal_name="PT Setor Pajak Niaga", npwp="0123456789012345", is_pkp=True)
        self.store, self.owner = done["store"], done["owner"]
        self.bca = add_bank_account(self.store, name="Bank BCA", kind="bank")

    def ppn(self, day, out, inn):
        """A month's sales and purchases, as their documents book them."""
        if out:
            post_entry(self.store, date=day, memo="jual", source=("t", f"o{day}"),
                amounts={CASH: out * 11, SALES: -out * 10, VAT: -out})
        if inn:
            post_entry(self.store, date=day, memo="beli", source=("t", f"i{day}"),
                amounts={INPUT_VAT: inn, "6900": inn * 10, CASH: -inn * 11})

    def balance(self, code):
        return next(a.balance for a in account_balances(self.store) if a.code == code)


class SettlementTests(Base):
    def test_kurang_bayar_lebih_bayar_and_kompensasi(self):
        self.ppn(dt.date(2025, 1, 10), D(12_886_500), D(6_875_000))
        spt.settle(self.store, 2025, 1, date=dt.date(2025, 2, 28), bank_account=self.bca, actor=self.owner)
        self.ppn(dt.date(2025, 2, 10), D(1_000_000), D(3_000_000))
        feb = spt.worksheet(self.store, 2025, 2)
        self.assertEqual((feb["out"], feb["in"], feb["overpaid"]), (D(1_000_000), D(3_000_000), D(2_000_000)))
        self.assertEqual(spt.worksheet(self.store, 2025, 1)["to_pay"], D(6_011_500))   # unchanged by its deposit
        spt.settle(self.store, 2025, 2, date=dt.date(2025, 3, 31), actor=self.owner)   # nothing to pay: kompensasi
        self.ppn(dt.date(2025, 3, 10), D(5_000_000), D(1_000_000))
        mar = spt.worksheet(self.store, 2025, 3)
        self.assertEqual((mar["carry_in"], mar["to_pay"]), (D(2_000_000), D(2_000_000)))
        spt.settle(self.store, 2025, 3, date=dt.date(2025, 4, 30), bank_account=self.bca, actor=self.owner)
        self.assertEqual((self.balance(VAT), self.balance(INPUT_VAT)), (D(0), D(0)))
        self.assertEqual(self.balance(self.bca.account.code), -D(6_011_500) - D(2_000_000))

    def test_refused_twice_too_early_or_without_a_bank_and_reversible(self):
        self.ppn(dt.date(2025, 1, 10), D(1_100_000), 0)
        with self.assertRaises(spt.SettlementError):
            spt.settle(self.store, 2025, 1, date=dt.date(2025, 1, 31), bank_account=self.bca)
        with self.assertRaises(spt.SettlementError):
            spt.settle(self.store, 2025, 1, date=dt.date(2025, 2, 10))
        spt.settle(self.store, 2025, 1, date=dt.date(2025, 2, 10), bank_account=self.bca)
        with self.assertRaises(spt.SettlementError):
            spt.settle(self.store, 2025, 1, date=dt.date(2025, 2, 11), bank_account=self.bca)
        spt.unsettle(self.store, 2025, 1)
        self.assertEqual(self.balance(VAT), D(1_100_000))
        self.assertEqual(spt.worksheet(self.store, 2025, 1)["to_pay"], D(1_100_000))

    def test_the_page_records_it_and_the_check_asks_for_it(self):
        self.ppn(dt.date(2025, 1, 10), D(1_100_000), D(100_000))

        def check(today):
            return next(c for c in controls.run_checks(self.store, today) if c.key == "ppn_settled")

        self.assertEqual(check(dt.date(2025, 2, 20)).status, controls.OK)     # still before the deadline
        self.assertEqual(check(dt.date(2025, 3, 5)).status, controls.WARN)
        client = Client()
        client.force_login(self.owner)
        url = f"{reverse('merchant-spt-ppn')}?month=2025-01"
        self.assertContains(client.get(url), "Catat setor")
        client.post(url, {"action": "settle", "date": "2025-02-27", "bank": self.bca.pk, "reference": "NTPN1"})
        self.assertIsNotNone(spt.settlement(self.store, 2025, 1))
        self.assertContains(client.get(url), "Setor PPN masa 01/2025 · NTPN1")
        self.assertEqual(check(dt.date(2025, 3, 5)).status, controls.OK)


class YearEndTests(Base):
    def test_a_saldo_awal_on_31_december_needs_no_closing_of_its_year(self):
        post_opening(self.store, date=dt.date(2024, 12, 31), banks={self.bca: 100_000_000})
        self.ppn(dt.date(2025, 3, 1), D(1_100_000), 0)
        self.assertEqual(closing.first_year(self.store, 2026), 2025)
        closing.close_year(self.store, 2025, today=dt.date(2026, 1, 31))
        self.assertEqual(closing.closed_years(self.store), [2025])

    def test_a_saldo_awal_with_the_years_trading_still_closes_first(self):
        post_opening(self.store, date=dt.date(2024, 12, 31), banks={self.bca: 100_000_000},
            lines={"4100": -50_000_000})
        self.ppn(dt.date(2025, 3, 1), D(1_100_000), 0)
        self.assertEqual(closing.first_year(self.store, 2026), 2024)

    def test_bank_first_on_the_balance_sheet_and_the_quarter_compares_with_the_quarter_before(self):
        self.ppn(dt.date(2025, 10, 10), D(1_100_000), D(500_000))
        post_entry(self.store, date=dt.date(2025, 10, 1), memo="setor", source=("t", "bank"),
            amounts={self.bca.account.code: 50_000_000, "3100": -50_000_000})
        codes = [row["code"] for row in reports.balance_sheet(self.store, dt.date(2025, 12, 31))["sections"]["current_assets"]]
        self.assertEqual(codes, sorted(codes))
        book = exports.quarter_workbook(self.store, 2025, 4)
        sheet = book["Neraca"]
        self.assertEqual(sheet["A1"].value, "PT Setor Pajak Niaga")       # the legal name on every report
        header = next(row for row in sheet.iter_rows(values_only=True) if row and row[0] == "Kode")
        self.assertEqual(header[2:4], ("31/12/2025", "30/09/2025"))
