"""Laba rugi, Neraca and Arus kas in the classic "Standar" layout (accounting/classic.py): the rows carry the
report's own figures, subtotals add up, and the pages show the sheet."""
import datetime as dt
from decimal import Decimal

from django.test import Client, TestCase

from apps.accounting import classic, reports
from apps.accounting.bank import add_bank_account
from apps.accounting.ledger import post_entry
from apps.accounting.opening import post_opening
from apps.shops.provisioning import install

START, END = dt.date(2026, 11, 1), dt.date(2026, 11, 30)


class ClassicReportTests(TestCase):
    def setUp(self):
        done = install(store_name="Toko Ceria", slug="toko-ceria", owner_name="Budi", owner_phone="081200000073",
            legal_name="PT Toko Ceria Abadi", npwp="0123456789012345")
        self.store, self.owner = done["store"], done["owner"]
        bca = add_bank_account(self.store, name="Bank BCA", kind="bank")
        bank = bca.account.code
        post_opening(self.store, date=dt.date(2026, 9, 30), banks={bca: 50_000_000},
            lines={"1600": 30_000_000, "1690": -6_000_000})
        post_entry(self.store, date=dt.date(2026, 11, 5), memo="jual", source=("t", "1"),
            amounts={"1250": 33_300_000, "4100": -30_000_000, "2100": -3_300_000})
        post_entry(self.store, date=dt.date(2026, 11, 8), memo="sewa", source=("t", "2"),
            amounts={"6300": 4_500_000, bank: -4_500_000})

    def test_rows_follow_the_report(self):
        rows = classic.profit_loss(reports.profit_and_loss(self.store, START, END))
        grand = rows[-1]
        self.assertEqual((grand["kind"], grand["label"], grand["amount"]), ("grand", "LABA (RUGI) BERSIH",
            Decimal(25_500_000)))
        sheet = reports.balance_sheet(self.store, END)
        rows = classic.balance_sheet(sheet)
        totals = {r["label"]: r["amount"] for r in rows if r["kind"] in ("sub", "grand")}
        self.assertEqual(totals["JUMLAH ASET"], totals["JUMLAH KEWAJIBAN DAN EKUITAS"])
        self.assertEqual(totals["Jumlah Aset Tidak Lancar"], Decimal(24_000_000))
        self.assertEqual(totals["Jumlah Kas dan Setara Kas"] + totals["Jumlah Piutang"], totals["Jumlah Aset Lancar"])
        flow = classic.cash_flow(reports.cash_flow(self.store, START, END))
        self.assertEqual(flow[-1]["amount"], Decimal(45_500_000))

    def test_pages_show_the_sheet(self):
        client = Client()
        client.force_login(self.owner)
        page = client.get(f"/books/accounting/profit-loss/?start={START}&end={END}")
        self.assertContains(page, "LAPORAN LABA RUGI")
        self.assertContains(page, "(Dinyatakan dalam Rupiah")
        self.assertContains(page, "PT TOKO CERIA ABADI")
        self.assertContains(page, "LABA (RUGI) BERSIH")
        page = client.get(f"/books/accounting/balance-sheet/?as_of={END}")
        self.assertContains(page, "JUMLAH KEWAJIBAN DAN EKUITAS")
        self.assertContains(page, "(6.000.000)")          # accumulated depreciation in parentheses
        self.assertContains(client.get(f"/books/accounting/cash-flow/?start={START}&end={END}"),
            "KAS DAN SETARA KAS AKHIR PERIODE")
