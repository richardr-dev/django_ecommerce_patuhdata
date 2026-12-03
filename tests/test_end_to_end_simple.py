"""End to end for a shop coming from a simple app or Excel (no Accurate, not PKP): the Saldo awal form, a product
list with stock, a month of sales from the sales sheet (WhatsApp paid in cash, Shopee through Shopee), the cash book
(capital in, electricity, wages, ads, paying the supplier owed at the start), Shopee's payout received, and the
month-end: every check clean, the balance sheet balanced, stock equal to Persediaan, profit as worked out by hand.

Opening 31/10/2026: Kas utama 2.000.000, stock 50 kaos x 40.000 = 2.000.000, owed to the supplier 1.000.000.
November: WA-1 10 kaos x 100.000 paid in cash; SHP-1 5 kaos 500.000, Shopee keeps 50.000 + ongkir 10.000, pays
440.000 into cash; cash book: modal +3.000.000, listrik -200.000, gaji -1.500.000, iklan -100.000, supplier -1.000.000.
Profit = 1.500.000 sales - 600.000 HPP - 50.000 komisi - 10.000 ongkir - 200.000 - 1.500.000 - 100.000 = -960.000.
Kas = 2.000.000 + 1.000.000 + 440.000 + 3.000.000 - 200.000 - 1.500.000 - 100.000 - 1.000.000 = 3.640.000."""
import datetime
from decimal import Decimal

from django.test import TestCase
from test_sheet_imports import xlsx

from apps.accounting import bank, controls, reports
from apps.accounting import cash_import as cash
from apps.accounting.inventory import opening_stock, reconciliation
from apps.accounting.ledger import account_balances
from apps.accounting.opening import post_opening
from apps.orders.setup_views import import_products, parse_import_rows
from apps.shops.provisioning import install
from apps.tax import invoice_batch, marketplace_costs, sheet_import

D = Decimal
CUTOFF, MONTH_END = datetime.date(2026, 10, 31), datetime.date(2026, 11, 30)
SALES_HEAD = ["Tanggal", "No. Pesanan", "SKU", "Jumlah", "Nama Pelanggan", "Saluran Penjualan", "Status", "Penjualan",
              "Penjualan Bersih", "Ongkir"]


class SimpleAppEndToEndTests(TestCase):
    def test_a_month_from_a_simple_app(self):
        done = install(store_name="Toko Kaos Uji", slug="kaos-uji", owner_name="Pemilik", owner_phone="081200000002")
        store, owner = done["store"], done["owner"]
        kas = bank.bank_accounts(store)[0]
        import_products(store, parse_import_rows([{"name": "Kaos Polos", "sku": "KAOS", "price": "100000",
            "cost_price": "40000", "stock": "50"}]), actor=owner)
        stock = opening_stock(store)
        post_opening(store, date=CUTOFF, banks={kas: D(2000000)}, payable=D(1000000),
            stock=(stock["shelf_value"], stock["mitra_value"]), actor=owner)
        text, _ = sheet_import.invoice_rows(store, xlsx([SALES_HEAD,
            ["03/11/2026", "WA-1", "KAOS", 10, "Rina", "WhatsApp", "Sales", 1000000, "", ""],
            ["04/11/2026", "SHP-1", "KAOS", 5, "Budi", "Shopee Toko Kaos", "Sales", 500000, 450000, 10000]]))
        plans = invoice_batch.parse_paste(store, text)
        self.assertEqual([p.errors for p in plans], [[], []])
        invoice_batch.create_all(store, plans, actor=owner, paid_account=kas)
        book = cash.plan(store, cash.rows_from_text(
            "01/11/2026; Tambahan modal; 3000000; ; Modal\n"
            "05/11/2026; Bayar listrik; ; 200000; Listrik\n"
            "25/11/2026; Gaji karyawan; ; 1500000; Gaji\n"
            "26/11/2026; Iklan Instagram; ; 100000; Iklan\n"
            "28/11/2026; Bayar utang supplier; ; 1000000; Utang supplier"), default_account=kas)
        mapping = {c["key"]: c["suggested"] for c in cash.categories(store, book)}
        self.assertEqual(sorted(mapping.values()), ["2300", "3100", "6200", "6400", "6600"])
        cash.save_categories(store, mapping)
        cash.create_all(store, cash.plan(store, cash.rows_from_text(
            "01/11/2026; Tambahan modal; 3000000; ; Modal\n"
            "05/11/2026; Bayar listrik; ; 200000; Listrik\n"
            "25/11/2026; Gaji karyawan; ; 1500000; Gaji\n"
            "26/11/2026; Iklan Instagram; ; 100000; Iklan\n"
            "28/11/2026; Bayar utang supplier; ; 1000000; Utang supplier"), default_account=kas), actor=owner)
        (shopee,) = marketplace_costs.owed_by_marketplace(store)
        marketplace_costs.receive(store, marketplace="shopee", amount=shopee["owed"], date=datetime.date(2026, 11, 20),
            bank_account=kas, actor=owner)

        bad = {c.key: (c.status, c.summary) for c in controls.run_checks(store, MONTH_END)
            if c.status in (controls.WARN, controls.FAIL, controls.ERROR)}
        self.assertEqual(bad, {})
        self.assertTrue(reports.balance_sheet(store, MONTH_END)["balanced"])
        self.assertEqual(reconciliation(store)["difference"], D(0))
        balances = {a.code: a.balance for a in account_balances(store)}
        self.assertEqual((balances[kas.account.code], balances["1400"], balances["2300"], balances["4100"],
            balances["5100"]), (D(3640000), D(1400000), D(0), D(1500000), D(600000)))
        profit = reports.profit_and_loss(store, datetime.date(2026, 11, 1), MONTH_END)["totals"]["net"]["amount"]
        self.assertEqual(profit, D(-960000))
