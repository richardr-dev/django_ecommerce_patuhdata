"""Bukukan PPh badan (tax/income_tax.py) from the SPT Tahunan worksheet.

Worked example (company on the general rates, 2025): revenue Rp1.000.000.000, costs Rp800.000.000 → commercial profit
Rp200.000.000; koreksi positif Rp10.000.000 → PKP Rp210.000.000; turnover within Rp4,8 miliar → all at 11% (Pasal 31E)
= Rp23.100.000. PPh 25 paid Rp12.000.000 (Kas & bank on 1530, typed as a credit) → PPh 29 kurang bayar Rp11.100.000.
Booked: Dr 9100 23.100.000 / Cr 1530 12.000.000 / Cr 2157 11.100.000; the worksheet still reads Rp200.000.000 profit
(before tax) and the year's net profit becomes Rp176.900.000."""
import datetime as dt
from decimal import Decimal

from django.test import Client, TestCase
from django.urls import reverse

from apps.accounting import closing, controls, full_statements
from apps.accounting.bank import add_bank_account
from apps.accounting.ledger import account_balances, post_entry
from apps.shops.provisioning import install
from apps.tax import fiscal, income_tax
from apps.tax.models import FiscalAdjustment
from apps.tax.services import tax_profile

D = Decimal
END = dt.date(2025, 12, 31)


class IncomeTaxTests(TestCase):
    def setUp(self):
        done = install(store_name="PT Badan", slug="pt-badan", owner_name="Pemilik", owner_phone="081200000079",
            legal_name="PT Badan Niaga", npwp="0123456789012345")
        self.store, self.owner = done["store"], done["owner"]
        profile = tax_profile(self.store)
        profile.pph_regime = "normal"
        profile.save()
        self.bca = add_bank_account(self.store, name="Bank BCA", kind="bank")
        bank = self.bca.account.code
        post_entry(self.store, date=dt.date(2025, 6, 1), memo="jual", source=("t", "s"),
            amounts={bank: 1_000_000_000, "4100": -1_000_000_000})
        post_entry(self.store, date=dt.date(2025, 6, 2), memo="biaya", source=("t", "c"),
            amounts={"6300": 800_000_000, bank: -800_000_000})
        post_entry(self.store, date=dt.date(2025, 7, 15), memo="PPh 25", source=("t", "p25"),
            amounts={"1530": 12_000_000, bank: -12_000_000})
        self.adjust(FiscalAdjustment.POSITIVE, 10_000_000, "Representasi tanpa daftar nominatif")
        self.adjust(FiscalAdjustment.CREDIT, 12_000_000, "PPh 25 Jan-Des")

    def adjust(self, kind, amount, text):
        FiscalAdjustment.objects.create(store=self.store, year=2025, kind=kind, amount=amount, description=text)

    def balance(self, code, **kw):
        return next((a.balance for a in account_balances(self.store, **kw) if a.code == code), D(0))

    def test_worked_example_books_once_and_the_worksheet_keeps_profit_before_tax(self):
        income_tax.book(self.store, 2025)
        self.assertEqual(self.balance("9100"), D(23_100_000))
        self.assertEqual(self.balance("1530"), D(0))
        self.assertEqual(self.balance("2157"), D(11_100_000))
        sheet = fiscal.worksheet(self.store, 2025)
        self.assertEqual((sheet["commercial"], sheet["tax"], sheet["pph29"]),
            (D(200_000_000), D(23_100_000), D(11_100_000)))
        entry, _, current = income_tax.status(self.store, 2025)
        self.assertTrue(current)
        self.assertEqual(income_tax.book(self.store, 2025), entry)            # unchanged: nothing posted again
        p = full_statements.build(self.store, 2025)
        self.assertEqual((p["pl"]["before_tax"], p["pl"]["income_tax"], p["pl"]["net"]),
            (D(200_000_000), D(23_100_000), D(176_900_000)))
        self.assertTrue(p["balanced"])

    def test_rebooks_after_a_change_and_books_lebih_bayar_as_a_claim(self):
        income_tax.book(self.store, 2025)
        self.adjust(FiscalAdjustment.CREDIT, 20_000_000, "PPh 22 impor")     # credits 32.000.000 > tax
        self.assertFalse(income_tax.status(self.store, 2025)[2])
        income_tax.book(self.store, 2025)
        self.assertEqual(self.balance("2157"), D(0))
        self.assertEqual(self.balance("1540"), D(8_900_000))
        self.assertEqual(self.balance("1530"), D(-20_000_000))   # PPh 22 impor typed but not paid through 1530
        check = next(c for c in controls.run_checks(self.store, dt.date(2026, 3, 1)) if c.key == "income_tax")
        self.assertEqual((check.status, check.title), (controls.WARN, "PPh 25 dibayar di muka minus"))
        income_tax.unbook(self.store, 2025)
        self.assertEqual((self.balance("9100"), self.balance("1540")), (D(0), D(0)))

    def test_the_check_asks_for_it_and_a_closed_year_refuses(self):
        def check(today):
            return next(c for c in controls.run_checks(self.store, today) if c.key == "income_tax")
        self.assertEqual(check(dt.date(2026, 3, 1)).status, controls.INFO)
        self.assertEqual(check(dt.date(2026, 5, 2)).status, controls.WARN)
        closing.close_year(self.store, 2025, today=dt.date(2026, 2, 1))
        with self.assertRaises(income_tax.IncomeTaxError):
            income_tax.book(self.store, 2025)

    def test_umkm_final_is_refused(self):
        profile = tax_profile(self.store)
        profile.pph_regime = "umkm_final"
        profile.save()
        with self.assertRaises(income_tax.IncomeTaxError):
            income_tax.book(self.store, 2025)

    def test_page_books_it(self):
        client = Client()
        client.force_login(self.owner)
        url = f"{reverse('merchant-spt-tahunan')}?year=2025"
        self.assertContains(client.get(url), "Bukukan PPh badan")
        client.post(url, {"action": "book", "year": 2025})
        self.assertIsNotNone(income_tax.booked(self.store, 2025))
        self.assertContains(client.get(url), "Sudah dibukukan")
        self.assertEqual(self.balance("9100", end=END), D(23_100_000))
