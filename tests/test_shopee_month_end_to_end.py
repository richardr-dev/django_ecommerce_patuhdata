"""A Shopee month through the real pages (2026-12-12, user: "the user will upload the shopee order to reconcile all
the invoices … calculate all the sales … and the inventory"): the order file → invoices, stock per size, HPP, money
owed by Shopee, a partial return; then the income file → fees, money into the bank, nothing owed; then the order
reconciliation, Laba per pesanan and every books check.

Worked example (company not PKP, no PPN):
  stock   Sepatu 41: 10, Sepatu 42: 5 (cost 300.000, price 500.000); Kaos: 20 (cost 40.000, price 100.000)
  file    S1 Selesai 2 x Sepatu 41 = 1.000.000; S2 Selesai 3 x Kaos = 300.000, 1 returned;
          S3 Batal 1 x Sepatu 42; S4 Sedang Dikirim 1 x Kaos (waits for a later file)
  after   invoices S1 1.000.000, S2 300.000 (nota kredit 100.000 for the returned Kaos, restocked)
          stock Sepatu 41: 8, Sepatu 42: 5, Kaos: 18; HPP 600.000 + 120.000 - 40.000 = 680.000
          owed by Shopee (1300) 1.300.000 - 100.000 = 1.200.000
  income  S1 released 898.750 (admin 100.000, proses 1.250); S2 178.750 (refund 100.000, admin 20.000, proses 1.250)
          → BCA 1.077.500, fees 122.500, 1300 = 0
"""
import datetime
from decimal import Decimal

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase, TransactionTestCase
from django.urls import reverse

from apps.accounting import bank, controls, inventory
from apps.accounting.ledger import account_balances, post_everything
from apps.catalog.models import InventoryLevel, Product, ProductVariant, Warehouse
from apps.channels.models import SalesChannel
from apps.shops.models import Store
from apps.tax.models import CreditNote, Invoice
from tests.test_marketplace_import_fixes import SHOPEE, _xlsx
from tests.test_marketplace_income import _shopee as income_file

D = Decimal


def order_row(order, sku, qty, price, *, status="Selesai", returned=0, name="Barang"):
    return [order, status, name, sku, "", str(price), str(price), str(qty), str(returned), "0", "0", "0", "budi",
        "Budi", "2026-11-20 10:00"]


class ShopeeMonthTests(TestCase):
    def setUp(self, suffix=""):
        self.owner = User.objects.create_user(f"shp-month{suffix}")
        self.store = Store.objects.create(owner=self.owner, name="Ruuma", slug=f"ruuma-shp{suffix}")
        self.client = Client()
        self.client.force_login(self.owner)
        self.gudang = Warehouse.objects.create(store=self.store, name="Gudang", code="G1")
        self.sepatu = Product.objects.create(store=self.store, name="Sepatu", slug="sepatu", sku="SPT",
            price=D(500_000), cost_price=D(300_000))
        self.s41 = ProductVariant.objects.create(product=self.sepatu, name="Hitam / 41", sku="SPT-41",
            price=D(500_000), cost_price=D(300_000))
        self.s42 = ProductVariant.objects.create(product=self.sepatu, name="Hitam / 42", sku="SPT-42",
            price=D(500_000), cost_price=D(300_000))
        self.kaos = Product.objects.create(store=self.store, name="Kaos", slug="kaos", sku="KAOS",
            price=D(100_000), cost_price=D(40_000))
        self.kaos_level = InventoryLevel.objects.create(warehouse=self.gudang, product=self.kaos, on_hand=0)
        # Opening stock as a client enters it before the books start: a movement each (Kelola stok / Impor produk).
        from apps.accounting.stock_adjustments import set_quantity
        set_quantity(self.store, variant=self.s41, warehouse=self.gudang, new_quantity=10, reason="opening")
        set_quantity(self.store, variant=self.s42, warehouse=self.gudang, new_quantity=5, reason="opening")
        set_quantity(self.store, level=self.kaos_level, new_quantity=20, reason="opening")
        self.channel = SalesChannel.objects.create(store=self.store, platform="shopee", name="Ruuma Shopee")
        self.bca = bank.add_bank_account(self.store, name="BCA")
        inventory.adjust_books(self.store, date=datetime.date(2026, 11, 1))     # opening stock in the books

    def balance(self, code):
        return {a.code: a.balance for a in account_balances(self.store)}.get(code, D(0))

    def test_a_shopee_month_from_the_order_file_to_nothing_owed(self):
        opening_stock_value = self.balance("1400")
        self.assertEqual(opening_stock_value, D(15 * 300_000 + 20 * 40_000))
        # 1. The Shopee order file, through Impor pesanan.
        page = self.client.post(reverse("merchant-import"), {"platform": "shopee",
            "states": ["completed", "cancelled", "returned"], "file": _xlsx(SHOPEE, [
                order_row("S1", "SPT-41", 2, 500_000, name="Sepatu"),
                order_row("S2", "KAOS", 3, 100_000, returned=1, name="Kaos"),
                order_row("S3", "SPT-42", 1, 500_000, status="Batal", name="Sepatu"),
                order_row("S4", "KAOS", 1, 100_000, status="Sedang Dikirim", name="Kaos")])}, follow=True)
        self.assertEqual(page.status_code, 200)
        post_everything()

        invoices = {i.order.external_order_id: i for i in Invoice.objects.filter(store=self.store).select_related(
            "order").exclude(status="void")}
        self.assertEqual(sorted(invoices), ["S1", "S2"])                       # S3 cancelled, S4 still shipping
        self.assertEqual((invoices["S1"].total, invoices["S2"].total), (D(1_000_000), D(300_000)))
        note = CreditNote.objects.get(invoice=invoices["S2"])
        self.assertEqual(note.total, D(100_000))                                # the returned Kaos

        for item in (self.s41, self.s42):
            item.refresh_from_db()
        self.kaos_level.refresh_from_db()
        self.assertEqual((self.s41.stock, self.s42.stock, self.kaos_level.on_hand), (8, 5, 18))
        self.assertEqual(self.balance("5100"), D(680_000))                      # HPP net of the restocked Kaos
        self.assertEqual(self.balance("1400"), opening_stock_value - D(680_000))
        self.assertEqual(self.balance("1300"), D(1_200_000))                    # owed by Shopee

        # 2. Shopee's income file (Income sudah dilepas), through Penghasilan marketplace, into BCA.
        upload = income_file([{"id": "S1", "net": 898_750, "price": 1_000_000, "admin": 100_000},
            {"id": "S2", "net": 178_750, "price": 300_000, "admin": 20_000, "refund": 100_000}])
        self.client.post(reverse("merchant-income-import"), {"channel": self.channel.pk, "bank_account": self.bca.pk,
            "file": SimpleUploadedFile("income.xlsx", upload.getvalue())})
        post_everything()
        self.assertEqual(self.balance("1300"), 0)                               # nothing owed any more
        self.assertEqual(self.balance(self.bca.account.code), D(1_077_500))
        fees = sum(self.balance(code) for code in ("6110", "6120", "6130", "6140", "6150"))
        self.assertEqual(fees, D(122_500))

        # 3. Per-order reconciliation, Laba per pesanan, every check of the books.
        recon = self.client.get(reverse("merchant-order-recon", args=[self.channel.pk]) + "?month=2026-11")
        self.assertEqual(recon.status_code, 200)
        released = {row.number: row.released for row in recon.context["rows"]}
        self.assertEqual((released["S1"], released["S2"]), (D(898_750), D(178_750)))
        profit = self.client.get(reverse("merchant-order-profit") + "?start=2026-11-01&end=2026-11-30")
        rows = {row.invoice.order.external_order_id: row for row in profit.context["page"].object_list}
        self.assertEqual(rows["S1"].profit, D(1_000_000 - 600_000 - 101_250))
        self.assertEqual(rows["S2"].profit, D(300_000 - 100_000 - 80_000 - 21_250))   # return and its cost back
        self.assertEqual(inventory.reconciliation(self.store)["difference"], 0)
        results = {c.key: c for c in controls.run_checks(self.store, datetime.date(2026, 12, 1))}
        for key in ("trial_balance", "unposted", "invoice_journal", "invoice_status", "receivable", "providers",
                "income", "inventory", "stock_movements", "inventory_by_item", "sale_cost_tie"):
            self.assertIn(results[key].status, ("ok", "info"), f"{key}: {results[key].summary}")


class InvoiceIssuedOutsideATransactionTests(TransactionTestCase):
    """The page's import runs in autocommit (no request-wide transaction). Issuing the invoice locks the number
    sequence, which used to fail there ("select_for_update cannot be used outside of a transaction"); the import
    swallowed it and the invoices waited for the worker. Django's TestCase hid it by wrapping every test."""

    def test_the_order_file_issues_its_invoices_at_once(self):
        ShopeeMonthTests.setUp(self)
        page = self.client.post(reverse("merchant-import"), {"platform": "shopee",
            "states": ["completed", "cancelled", "returned"], "file": _xlsx(SHOPEE, [
                order_row("T1", "SPT-41", 2, 500_000, name="Sepatu")])}, follow=True)
        self.assertEqual(page.status_code, 200)
        invoice = Invoice.objects.get(store=self.store)
        self.assertEqual(invoice.total, D(1_000_000))
        self.assertTrue(invoice.number)


class SameOrderNumberInTwoCompaniesTests(TestCase):
    balance = ShopeeMonthTests.balance

    """Payment keys are unique per provider, not per company. The same Shopee file uploaded into a second company
    used to move the first company's payment (and its sale entry and payout) into the second one's books."""

    def test_each_company_keeps_its_own_payment_sale_and_payout(self):
        ShopeeMonthTests.setUp(self)
        first, first_channel = self.store, self.channel
        file_rows = [order_row("S1", "SPT-41", 2, 500_000, name="Sepatu")]
        self.client.post(reverse("merchant-import"), {"platform": "shopee", "states": ["completed"],
            "file": _xlsx(SHOPEE, file_rows)})
        post_everything()
        first_sale = self.balance("4100")
        self.assertEqual(first_sale, D(1_000_000))
        ShopeeMonthTests.setUp(self, "-2")   # a second company, same shop file
        self.assertNotEqual(self.store, first)
        self.client.post(reverse("merchant-import") + f"?store={self.store.pk}", {"platform": "shopee",
            "states": ["completed"], "file": _xlsx(SHOPEE, file_rows)})
        post_everything()
        self.assertEqual(self.balance("4100"), D(1_000_000))
        self.assertEqual({a.code: a.balance for a in account_balances(first)}.get("4100"), first_sale)
        first_payment = Invoice.objects.get(store=first).order.payment_transactions.get(kind="payment")
        second_payment = Invoice.objects.get(store=self.store).order.payment_transactions.get(kind="payment")
        self.assertNotEqual(first_payment.pk, second_payment.pk)
        self.assertEqual(second_payment.external_id, f"S1~{self.store.pk}")
        # The second company's income file still finds its own payment.
        page = self.client.post(reverse("merchant-income-import") + f"?store={self.store.pk}", {
            "channel": self.channel.pk, "bank_account": self.bca.pk, "file": SimpleUploadedFile("income.xlsx",
                income_file([{"id": "S1", "net": 898_750, "price": 1_000_000, "admin": 100_000}]).getvalue())})
        self.assertEqual(page.status_code, 200)
        self.assertEqual(self.balance(self.bca.account.code), D(898_750))
        self.assertEqual(first_channel.store, first)
        self.assertEqual(Invoice.objects.get(store=first).order.payment_transactions.get().external_id, "S1")


class CancelledOrderGetsNoInvoiceTests(TestCase):
    """A cancelled Shopee order sat in "Belum diterbitkan" with a Terbitkan button, and "Terbitkan semua" would have
    booked it as a sale."""

    def test_a_cancelled_order_is_not_offered_or_issued(self):
        ShopeeMonthTests.setUp(self)
        self.client.post(reverse("merchant-import"), {"platform": "shopee", "states": ["completed", "cancelled"],
            "file": _xlsx(SHOPEE, [order_row("S1", "SPT-41", 1, 500_000, name="Sepatu"),
                order_row("S3", "SPT-42", 1, 500_000, status="Batal", name="Sepatu")])})
        cancelled = self.store.orders.get(status="cancelled")
        page = self.client.get(reverse("merchant-sales-invoices"))
        self.assertNotContains(page, "belum punya invoice")
        self.assertContains(page, "Pesanan dibatalkan")
        self.assertNotContains(page, reverse("merchant-invoice-issue", args=[cancelled.id]))
        self.client.post(reverse("merchant-sales-invoices"), {"action": "bulk_issue"})
        self.client.post(reverse("merchant-invoice-issue", args=[cancelled.id]))
        self.assertFalse(Invoice.objects.filter(order=cancelled).exists())
        self.assertEqual(Invoice.objects.filter(store=self.store).count(), 1)
