"""Impor buku kas: a simple app's or Excel cash book becomes Terima uang / Kirim uang, each category mapped once and
remembered, a re-uploaded month skipped row by row."""
from decimal import Decimal

from django.urls import reverse
from test_books import balance
from test_sales_docs import Base
from test_sheet_imports import xlsx

from apps.accounting import bank
from apps.accounting import cash_import as service
from apps.accounting.models import CashCategory, CashTransaction

D = Decimal
HEAD = ["Tanggal", "Catatan", "Pemasukan", "Pengeluaran", "Kategori"]
BOOK = [["01/11/2026", "Setoran modal", 10000000, "", "Modal"],
        ["03/11/2026", "Bayar listrik toko", "", 450000, "Listrik"],
        ["05/11/2026", "Gaji Andi", "", 2500000, "Gaji"],
        ["07/11/2026", "Beli galon", "", 20000, "Lain2"]]


class CashImportTests(Base):
    def plan(self, rows=BOOK, head=HEAD):
        return service.plan(self.store, service.rows_from_file(xlsx([head, *rows])), default_account=self.main)

    def test_categories_are_suggested_mapped_once_and_remembered(self):
        rows = self.plan()
        cats = {c["category"]: c["suggested"] for c in service.categories(self.store, rows)}
        self.assertEqual(cats, {"Modal": "3100", "Listrik": "6600", "Gaji": "6200", "Lain2": ""})
        self.assertEqual(len(service.problems(rows)), 4)             # nothing goes in before each category has an account
        with self.assertRaises(service.CashImportError):
            service.create_all(self.store, rows)
        service.save_categories(self.store, {c["key"]: c["suggested"] or "6900"
            for c in service.categories(self.store, rows)})
        made = service.create_all(self.store, self.plan())
        self.assertEqual(len(made), 4)
        self.assertEqual((balance(self.store, self.main.account.code), balance(self.store, "6600"),
            balance(self.store, "6200"), balance(self.store, "6900"), balance(self.store, "3100")),
            (D(7030000), D(450000), D(2500000), D(20000), D(10000000)))
        self.assertEqual(CashCategory.objects.count(), 4)
        again = self.plan(BOOK + [["10/11/2026", "Bayar listrik gudang", "", 300000, "Listrik"]])
        self.assertEqual([r.duplicate for r in again], [True, True, True, True, False])
        self.assertEqual(len(service.create_all(self.store, again)), 1)   # only the new line, already mapped

    def test_amount_with_type_or_sign_and_the_account_column(self):
        bca = bank.add_bank_account(self.store, name="BCA")
        rows = self.plan([["01/11/2026", "Jual tunai", 300000, "masuk", "Penjualan", "BCA"],
            ["02/11/2026", "Parkir", -5000, "", "Transport", ""],
            ["03/11/2026", "Iklan Shopee", 150000, "Pengeluaran", "Iklan", "Dompet X"]],
            head=["Tanggal", "Keterangan", "Jumlah", "Jenis", "Kategori", "Rekening"])
        self.assertEqual([(r.direction, r.amount) for r in rows], [("in", D(300000)), ("out", D(5000)),
            ("out", D(150000))])
        self.assertEqual((rows[0].bank_account, rows[1].bank_account), (bca, self.main))
        self.assertIn("Dompet X", rows[2].errors[0])
        service.save_categories(self.store, {c["key"]: c["suggested"] for c in service.categories(self.store, rows)})
        self.assertEqual(service.sales_warning(self.plan([["01/11/2026", "Jual tunai", 300000, "masuk", "Penjualan",
            "BCA"]], head=["Tanggal", "Keterangan", "Jumlah", "Jenis", "Kategori", "Rekening"])), D(300000))

    def test_the_page_checks_maps_and_creates(self):
        self.client.force_login(self.owner)
        url = reverse("merchant-cash-import")
        text = "01/11/2026; Bayar listrik; ; 450000; Listrik"
        page = self.client.post(url, {"action": "check", "rows": text, "bank": self.main.pk})
        self.assertContains(page, "Kategori → akun")
        key = "out:listrik"
        page = self.client.post(url, {"action": "categories", "rows": text, "bank": self.main.pk, f"cat_{key}": "6600"})
        self.assertContains(page, "Catat 1 transaksi")
        self.client.post(url, {"action": "create", "rows": text, "bank": self.main.pk, f"cat_{key}": "6600",
            "idem": "k1"})
        self.assertEqual(CashTransaction.objects.filter(store=self.store, kind="spend").count(), 1)


class CashTransferTests(Base):
    def test_a_transfer_written_on_both_accounts_is_one_transfer(self):
        bca = bank.add_bank_account(self.store, name="BCA")
        text = ("01/11/2026; Setor modal; 5000000; ; Modal; BCA\n"
                "02/11/2026; Tarik tunai BCA; ; 1000000; Tarik tunai; BCA\n"
                "02/11/2026; Tarik tunai BCA; 1000000; ; Tarik tunai; " + self.main.name)
        rows = service.plan(self.store, service.rows_from_text(text), default_account=self.main)
        cats = {c["key"]: c["suggested"] for c in service.categories(self.store, rows)}
        self.assertEqual(cats["out:tarik tunai"], self.main.account.code)       # out of BCA → the main cash account
        cats["in:tarik tunai"] = bca.account.code                               # into Kas ← from BCA
        service.save_categories(self.store, cats)
        rows = service.plan(self.store, service.rows_from_text(text), default_account=self.main)
        self.assertEqual([(r.duplicate, r.other_side) for r in rows], [(False, False), (False, False), (True, True)])
        made = service.create_all(self.store, rows)
        self.assertEqual([t.kind for t in made], ["receive", "transfer"])
        self.assertEqual((balance(self.store, bca.account.code), balance(self.store, self.main.account.code)),
            (D(4000000), D(1000000)))
        again = service.plan(self.store, service.rows_from_text(text), default_account=self.main)
        self.assertTrue(all(r.duplicate for r in again))
