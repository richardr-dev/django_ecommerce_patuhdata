"""End to end: a company moving from Accurate on a cut-off date, one month of trading, and the month-end close.

Cut-off 31/10/2026 (PKP). Master data through the imports, open invoices and bills per document, Accurate's trial
balance as the Saldo awal, then November: a purchase bill received into stock, the old supplier bill paid, a sales
sheet with Shopee orders (one partly returned) and a WhatsApp sale paid into BCA, the old customer invoice paid by an
imported receipt, rent paid, and Shopee's payout received. At the end every check passes, the balance sheet
balances, stock equals Persediaan, PPN keluaran and masukan are what the documents say, and nothing is owed by Shopee.
"""
import datetime
from decimal import Decimal

from django.test import TestCase
from test_sheet_imports import xlsx

from apps.accounting import (
    assets,
    bank,
    bill_import,
    closing,
    controls,
    opening_bills,
    reports,
    supplier_import,
)
from apps.accounting import trial_balance as tb
from apps.accounting.inventory import reconciliation
from apps.accounting.ledger import account_balances
from apps.accounting.models import BankAccount, Bill, CashTransaction
from apps.accounting.payables import pay_bill
from apps.orders.setup_views import import_products, parse_import_rows
from apps.shops import customer_import
from apps.shops.provisioning import install
from apps.tax import (
    invoice_batch,
    marketplace_costs,
    opening_invoices,
    receipt_import,
    sheet_import,
    spt,
)
from apps.tax.models import Invoice

D = Decimal
CUTOFF = datetime.date(2026, 10, 31)
MONTH_END = datetime.date(2026, 11, 30)
TB_HEAD = ["No. Akun", "Nama Akun", "Tipe Akun", "Saldo Akhir"]
TB = [
    ["1-1001", "Kas Kecil", "Kas & Bank", 5000000],
    ["1-1002", "Bank BCA", "Kas & Bank", 60000000],
    ["1-1200", "Piutang Usaha", "Akun Piutang", 8000000],
    ["1-1400", "Persediaan Barang Dagang", "Persediaan", 40000000],
    ["1-2100", "Kendaraan", "Aktiva Tetap", 150000000],
    ["1-2190", "Akumulasi Penyusutan Kendaraan", "Akumulasi Penyusutan", -50000000],
    ["2-1100", "Hutang Usaha", "Akun Hutang", -5000000],
    ["2-1200", "PPN Keluaran", "Hutang Lancar Lainnya", -2000000],
    ["2-2000", "Hutang Bank Jangka Panjang", "Hutang Jangka Panjang", -60000000],
    ["3-1000", "Modal Disetor", "Ekuitas", -100000000],
    ["3-2000", "Laba Ditahan", "Ekuitas", -46000000],
]
SALES_HEAD = ["Tanggal", "No. Pesanan", "SKU", "Jumlah", "Nama Pelanggan", "Saluran Penjualan", "Status", "Penjualan",
              "Penjualan Bersih", "Ongkir"]


class EndToEndBooksTests(TestCase):
    def setUp(self):
        done = install(store_name="PT Sinar Uji", slug="sinar-uji", owner_name="Pemilik", owner_phone="081200000001", legal_name="PT Sinar Uji",
            npwp="0123456789012345", is_pkp=True)
        self.store, self.owner = done["store"], done["owner"]

    def balances(self):
        return {a.code: a.balance for a in account_balances(self.store)}

    def migrate(self):
        customer_import.import_customers(self.store, customer_import.parse([
            {"nama": "Toko Maju", "nomor_pelanggan": "C.0001", "telepon": "0811000001"}]))
        supplier_import.import_suppliers(self.store, supplier_import.parse([
            {"kode_supplier": "V.00001", "nama": "PT Pabrik Sepatu", "termin_hari": "30"}]))
        import_products(self.store, parse_import_rows([
            {"name": "Sepatu Zenko 41", "sku": "SPT-41", "price": "555000", "cost_price": "300000", "stock": "100"},
            {"name": "Kaos Zenko L", "sku": "KAOS-L", "price": "111000", "cost_price": "50000", "stock": "200"}]),
            actor=self.owner)
        opening_invoices.import_rows(self.store, opening_invoices.parse(
            "Toko Maju;INV-0901;15/10/2026;14/11/2026;8000000"))
        opening_bills.import_rows(self.store, opening_bills.parse(
            "PT Pabrik Sepatu;PB-0950;20/10/2026;19/11/2026;5000000"))
        imported = tb.upload(self.store, xlsx([TB_HEAD, *TB]), date=CUTOFF, actor=self.owner)
        result = tb.check(imported)
        self.assertEqual((result["problems"], result["warnings"]), ([], []))
        tb.post(imported, actor=self.owner)
        comparison, difference = tb.compare(imported)
        self.assertEqual(difference, D(0), comparison)
        # the vehicle in Accurate's books: registered with its accumulated depreciation, nothing booked again
        (car,) = assets.import_opening(self.store, assets.parse_opening(
            "Mobil box L300;15/03/2023;150.000.000;50.000.000;96;0"), actor=self.owner)
        self.assertEqual((assets.book_value(car), assets.monthly_charge(car)), (D(100000000), D("1923076.92")))
        return BankAccount.objects.get(store=self.store, name="Bank BCA")

    def trade(self, bca):
        plans = bill_import.plan(self.store, "PB-1101;PT Pabrik Sepatu;03/11/2026;03/12/2026;SPT-41;20;300000",
            add_vat=True)
        self.assertEqual([p.errors for p in plans], [[]])
        bill_import.create_all(self.store, plans, actor=self.owner, receive=True)
        old_bill = Bill.objects.get(store=self.store, number="PB-0950")
        pay_bill(old_bill, amount=old_bill.amount_due, paid_on=datetime.date(2026, 11, 10), bank_account=bca,
            actor=self.owner)
        text, _notes = sheet_import.invoice_rows(self.store, xlsx([SALES_HEAD,
            ["05/11/2026", "SHP-1", "SPT-41", 2, "Budi", "Shopee Zenko", "Sales", 1110000, 999000, 20000],
            ["06/11/2026", "SHP-2", "KAOS-L", 1, "Sari", "Shopee Zenko", "Sales", 111000, 99900, ""],
            ["06/11/2026", "SHP-2", "SPT-41", 1, "Sari", "Shopee Zenko", "Retur", 555000, 499500, ""],
            ["07/11/2026", "WA-1", "KAOS-L", 3, "Rudi", "WhatsApp", "Sales", 333000, "", ""]]))
        plans = invoice_batch.parse_paste(self.store, text, inclusive=True)
        self.assertEqual([p.errors for p in plans], [[], [], []])
        invoice_batch.create_all(self.store, plans, actor=self.owner, paid_account=bca)
        receipts = receipt_import.plan(self.store, "20/11/2026;Toko Maju;RC-1;INV-0901;8000000;transfer;Bank BCA")
        self.assertEqual([r.errors for r in receipts], [[]])
        receipt_import.create_all(self.store, receipts, actor=self.owner)
        bank.record_cash_transaction(self.store, kind=CashTransaction.SPEND, bank_account=bca,
            date=datetime.date(2026, 11, 25), lines=[("6300", "Sewa toko November", D(3000000))],
            description="Sewa toko", actor=self.owner)
        assets.depreciate(self.store, through=MONTH_END, actor=self.owner)    # November only: 44 of 96 months used
        (shopee,) = marketplace_costs.owed_by_marketplace(self.store)
        marketplace_costs.receive(self.store, marketplace="shopee", amount=shopee["owed"],
            date=datetime.date(2026, 11, 28), bank_account=bca, actor=self.owner)

    def test_migrate_trade_and_close_a_month(self):
        bca = self.migrate()
        self.trade(bca)
        checks = {c.key: c for c in controls.run_checks(self.store, MONTH_END)}
        bad = {key: (c.status, c.summary) for key, c in checks.items() if c.status in (controls.FAIL, controls.ERROR,
            controls.WARN)}
        self.assertEqual(bad, {})
        sheet = reports.balance_sheet(self.store, MONTH_END)
        self.assertTrue(sheet["balanced"], sheet["difference"])
        self.assertEqual(reconciliation(self.store)["difference"], D(0))
        self.assertEqual(marketplace_costs.owed_by_marketplace(self.store)[0]["owed"], D(0))
        self.assertEqual(Invoice.objects.filter(store=self.store).exclude(status=Invoice.STATUS_PAID).exclude(
            status=Invoice.STATUS_VOID).count(), 0)
        b = self.balances()
        self.assertEqual({code: b[code] for code in ("1400", "1500", "1600", "1690", "2100", "2300", "4100", "4800",
            "5100", "6110", "6300", "6700", "6950")}, {"1400": D(45200000), "1500": D(660000), "1600": D(150000000),
            "1690": D("-51923076.92"), "2100": D(2154000), "2300": D(6660000), "4100": D(1900000), "4800": D(-500000),
            "5100": D(800000), "6110": D(122100), "6300": D(3000000), "6700": D(20000), "6950": D("1923076.92")})
        bca = BankAccount.objects.get(store=self.store, name="Bank BCA")
        self.assertEqual(b[bca.account.code], D(61411900))    # 60 jt - 5 jt + 0,333 jt + 8 jt - 3 jt + Shopee 1.078.900
        self.assertEqual((spt.keluaran(self.store, 2026, 11), spt.masukan(self.store, 2026, 11)),
            (D(154000), D(660000)))
        profit = reports.profit_and_loss(self.store, datetime.date(2026, 11, 1), MONTH_END)["totals"]["net"]["amount"]
        self.assertEqual(profit, D(1900000) - D(500000) - D(800000) - D(122100) - D(20000) - D(3000000)
            - D("1923076.92"))
        steps, _first, _last = closing.month_checklist(self.store, 2026, 11, MONTH_END)
        open_steps = [s["title"] for s in steps if not s["done"]]
        self.assertEqual(open_steps, ["SPT Masa PPN bulan ini sudah diperiksa"])   # the one step a person confirms
