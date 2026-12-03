"""Migration from Accurate on a cut-off date: its Neraca Saldo becomes the Saldo awal entry.

Worked example (31/12/2026): Kas 5.000.000, Bank BCA 40.000.000, Piutang usaha 12.000.000 (8.000.000 entered per
invoice), Persediaan 30.000.000 (the products hold 30.000.000), Kendaraan 150.000.000, Akumulasi penyusutan
kendaraan (50.000.000), Utang usaha (7.000.000), PPN keluaran (2.000.000), Utang bank (60.000.000), Modal disetor
(100.000.000), Laba ditahan (18.000.000). After posting every account equals Accurate, Piutang usaha is 8.000.000
per invoice + 4.000.000 as a total, Persediaan comes from the stock per item, and Modal pemilik is 100.000.000."""
import datetime
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import Client, TestCase
from django.urls import reverse
from test_sheet_imports import xlsx

from apps.accounting import trial_balance as tb
from apps.accounting.ledger import account_balances
from apps.accounting.models import BankAccount, TrialBalanceImport
from apps.accounting.opening import existing
from apps.catalog.models import InventoryLevel, Product, Warehouse
from apps.shops.models import Store
from apps.tax import opening_invoices

D = Decimal
DAY = datetime.date(2026, 12, 31)
HEAD = ["No. Akun", "Nama Akun", "Tipe Akun", "Akun Induk", "Saldo Akhir"]
ROWS = [
    ["1-1000", "Kas dan Setara Kas", "Kas & Bank", "", 45000000],      # a parent: left out
    ["1-1001", "Kas Kecil", "Kas & Bank", "1-1000", 5000000],
    ["1-1002", "Bank BCA", "Kas & Bank", "1-1000", 40000000],
    ["1-1200", "Piutang Usaha", "Akun Piutang", "", 12000000],
    ["1-1400", "Persediaan Barang Dagang", "Persediaan", "", 30000000],
    ["1-2100", "Kendaraan", "Aktiva Tetap", "", 150000000],
    ["1-2190", "Akumulasi Penyusutan Kendaraan", "Akumulasi Penyusutan", "", -50000000],
    ["2-1100", "Hutang Usaha", "Akun Hutang", "", -7000000],
    ["2-1200", "PPN Keluaran", "Hutang Lancar Lainnya", "", -2000000],
    ["2-2000", "Hutang Bank Jangka Panjang", "Hutang Jangka Panjang", "", -60000000],
    ["3-1000", "Modal Disetor", "Ekuitas", "", -100000000],
    ["3-2000", "Laba Ditahan", "Ekuitas", "", -18000000],
    ["", "Total", "", "", 0],
]


class TrialBalanceImportTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user("migrator")
        self.store = Store.objects.create(owner=self.owner, name="PT Sinar", slug="sinar")
        warehouse = Warehouse.objects.create(store=self.store, code="G1", name="Gudang")
        product = Product.objects.create(store=self.store, sku="SPT-41", name="Sepatu", slug="sepatu",
            price=500000, cost_price=Decimal(300000))
        InventoryLevel.objects.create(warehouse=warehouse, product=product, on_hand=100)   # 100 x 300.000

    def balances(self):
        return {a.code: a.balance for a in account_balances(self.store)}

    def test_the_worked_example_posts_and_ties_to_accurate(self):
        opening_invoices.import_rows(self.store, opening_invoices.parse(
            "Toko Maju;INV-0901;01/12/2026;31/01/2027;8000000"))
        imported = tb.upload(self.store, xlsx([HEAD, *ROWS]), date=DAY)
        rows = {row.code: row for row in imported.rows.all()}
        self.assertNotIn("1-1000", rows)                                   # the parent row is left out
        self.assertEqual((rows["1-1001"].target, rows["1-1002"].target), ("cash", "bank"))
        result = tb.check(imported)
        self.assertEqual((result["debit"], result["credit"], result["problems"]), (D(237000000), D(237000000), []))
        self.assertEqual(result["receivable"], {"old": D(12000000), "documents": D(8000000), "total": D(4000000)})
        self.assertEqual(result["warnings"], [])
        tb.post(imported, actor=self.owner)
        self.assertTrue(existing(self.store))
        self.assertEqual(existing(self.store).date, DAY)
        comparison, difference = tb.compare(TrialBalanceImport.objects.get(store=self.store))
        self.assertEqual(difference, D(0), comparison)
        balances = self.balances()
        self.assertEqual((balances["1250"], balances["1400"], balances["2300"], balances["2500"], balances["3100"],
            balances["3300"], balances["2100"]), (D(12000000), D(30000000), D(7000000), D(60000000), D(100000000),
            D(18000000), D(2000000)))
        self.assertEqual(sorted(BankAccount.objects.filter(store=self.store).values_list("name", "kind")
            .exclude(account__code="1100")), [("Bank BCA", "bank"), ("Kas Kecil", "cash")])
        new = {row.code: row.account for row in imported.rows.select_related("account")}
        self.assertEqual((new["1-2100"].code, new["1-2190"].code), ("1600", "1690"))   # the asset register's accounts

    def test_an_unbalanced_file_is_refused_and_nothing_is_kept(self):
        with self.assertRaises(tb.TrialBalanceError) as caught:
            tb.upload(self.store, xlsx([HEAD, ["1-1001", "Kas Kecil", "Kas & Bank", "", 5000000],
                ["3-1000", "Modal Disetor", "Ekuitas", "", -4000000]]), date=DAY)
        self.assertIn("tidak seimbang", str(caught.exception))
        self.assertFalse(TrialBalanceImport.objects.exists())

    def test_balances_written_on_their_normal_side_and_debit_credit_columns(self):
        positive = [["1-1001", "Kas Kecil", "Kas & Bank", "", 5000000], ["1-1400", "Persediaan", "Persediaan", "",
            30000000], ["3-1000", "Modal Disetor", "Ekuitas", "", 35000000]]
        rows = {row.code: row.balance for row in tb.parse(xlsx([HEAD, *positive]))}
        self.assertEqual(rows["3-1000"], D(-35000000))
        split = tb.parse(xlsx([["No. Akun", "Nama Akun", "Debit", "Kredit"], ["1-1001", "Kas Kecil", "1.000.000", ""],
            ["2-1100", "Hutang Usaha", "", "1.000.000"]]))
        self.assertEqual([row.balance for row in split], [D(1000000), D(-1000000)])

    def test_stock_differing_from_accurate_is_warned_and_a_second_opening_refused(self):
        rows = [r for r in ROWS if r[0] != "1-1200"]
        rows = [[*r[:4], 40000000] if r[0] == "1-1400" else r for r in rows]
        rows = [[*r[:4], -16000000] if r[0] == "3-2000" else r for r in rows]
        imported = tb.upload(self.store, xlsx([HEAD, *rows]), date=DAY)
        result = tb.check(imported)
        self.assertTrue(result["ready"])
        self.assertIn("nilai stok per barang", result["warnings"][0])
        tb.post(imported)
        with self.assertRaises(tb.TrialBalanceError):
            tb.upload(self.store, xlsx([HEAD, *ROWS]), date=DAY)

    def test_the_page_uploads_maps_and_posts(self):
        client = Client()
        client.force_login(self.owner)
        url = reverse("merchant-opening-trial-balance")
        self.assertContains(client.get(url), "Urutan migrasi")
        client.post(url, {"action": "upload", "date": "2026-12-31", "file": xlsx([HEAD, *ROWS], name="neraca.xlsx")})
        imported = TrialBalanceImport.objects.get(store=self.store)
        page = client.get(url)
        self.assertContains(page, "Kendaraan")
        self.assertContains(page, "Posting saldo awal")
        laba = imported.rows.get(code="3-2000")
        targets = {f"t_{row.pk}": row.target for row in imported.rows.all()}
        response = client.post(url, {**targets, "action": "post"}, follow=True)
        self.assertContains(response, "Cocokkan dengan Accurate")
        laba.refresh_from_db()
        self.assertEqual(laba.account.code, "3300")


class MigratedDetailsTests(TrialBalanceImportTests):
    """Uang muka pelanggan, Utang PPh and Utang gaji come over with their details, so the checks stay clean."""

    def status(self, key):
        from apps.accounting import controls
        return next(c.status for c in controls.run_checks(self.store, datetime.date(2027, 1, 5)) if c.key == key)

    def test_deposits_pph_and_salaries_owed_at_the_cut_off(self):
        from apps.accounting import bank
        from apps.accounting.models import CashTransaction, Withholding
        from apps.tax.receipts import credit_balance
        rows = [["1-1001", "Kas Kecil", "Kas & Bank", "", 37000000],
                ["2-1300", "Uang Muka Pelanggan", "Hutang Lancar Lainnya", "", -4000000],
                ["2-1400", "Utang PPh 21", "Hutang Lancar Lainnya", "", -1000000],
                ["2-1500", "Utang Gaji", "Hutang Lancar Lainnya", "", -2000000],
                ["3-1000", "Modal Disetor", "Ekuitas", "", -30000000]]
        tb.post(tb.upload(self.store, xlsx([HEAD, *rows]), date=DAY))
        self.assertEqual((self.status("customer_credit"), self.status("withholding"), self.status("payroll")),
            ("warn", "warn", "ok"))       # salaries owed at the cut-off count until paid
        self.assertEqual([(d["label"], d["book"], d["itemised"]) for d in tb.details(self.store)],
            [("Uang muka pelanggan", D(4000000), D(0)), ("Utang PPh", D(1000000), D(0))])
        tb.add_opening_credits(self.store, "Toko Maju; 3.000.000\nSari; 1.000.000")
        tb.add_opening_withholdings(self.store, "21; 1.000.000; Karyawan Desember")
        self.assertEqual((self.status("customer_credit"), self.status("withholding")), ("ok", "ok"))
        self.assertEqual(credit_balance(self.store, None, "Sari"), D(0))     # held by the customer record
        self.assertEqual(Withholding.objects.get().kind, "pph21")
        cash = BankAccount.objects.get(store=self.store, name="Kas Kecil")
        bank.record_cash_transaction(self.store, kind=CashTransaction.SPEND, bank_account=cash,
            date=datetime.date(2027, 1, 3), lines=[("2170", "Gaji Desember", D(2000000))], description="Gaji")
        self.assertEqual(self.status("payroll"), "ok")
