"""Tutup bulan: one month as seven steps (``accounting/month_close.py``), and the checks behind it stay quick."""
from datetime import date, timedelta
from decimal import Decimal

from django.contrib.auth.models import User
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from test_sales_docs import Base

from apps.accounting import month_close
from apps.accounting.bank import bank_accounts
from apps.accounting.ledger import locked_through
from apps.accounting.models import BankStatementLine, Bill, JournalEntry, LedgerLock, Supplier
from apps.accounting.todo import todo_items
from apps.catalog.models import Product, ProductVariant
from apps.orders.page_help import PAGE_HELP
from apps.orders.stock import stock_audit
from apps.orders.templatetags.merchant_nav import NAV
from apps.shops.models import StoreStaff


class MonthCloseTests(Base):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.owner)
        self.today = timezone.localdate()
        self.last = self.today.replace(day=1) - timedelta(days=1)     # the month before this one
        self.url = reverse("merchant-month-close")

    def step(self, key, today=None):
        close = month_close.build(self.store, self.last.year, self.last.month, today or self.today)
        return next(s for s in close["steps"] if s["key"] == key)

    def todo(self, key, today=None):
        return " ".join(r["text"] for r in self.step(key, today)["rows"] if r["state"] == "todo")

    def test_the_month_comes_from_the_address_or_is_the_one_before(self):
        self.assertEqual(month_close.parse_month("2026-02", date(2026, 12, 23)), (2026, 2))
        for junk in (None, "", "2026-13", "abc", "99999-01", "2026"):
            self.assertEqual(month_close.parse_month(junk, date(2026, 1, 5)), (2025, 12), junk)
        self.assertEqual(month_close.month_end(2026, 12), date(2026, 12, 31))

    def test_each_step_names_what_is_open(self):
        self.assertIn("Belum ada penjualan", self.todo("sales"))
        self.assertEqual((self.step("money")["open"], self.step("money")["unchecked"]), (0, True))   # advice, no tick
        bank = bank_accounts(self.store)[0]
        line = BankStatementLine.objects.create(store=self.store, bank_account=bank, date=self.last, description="TRSF",
            amount=Decimal(50_000), import_key="mc-1")
        self.assertIn("1 mutasi belum dicocokkan", self.todo("money"))
        BankStatementLine.objects.filter(pk=line.pk).update(status=BankStatementLine.IGNORED)
        self.assertTrue(self.step("money")["done"])
        BankStatementLine.objects.filter(pk=line.pk).update(date=self.last - timedelta(days=40))
        self.assertIn("mutasi bulan ini belum diimpor", self.todo("money"))
        supplier = Supplier.objects.create(store=self.store, name="PT Kain")
        Bill.objects.create(store=self.store, supplier=supplier, number="T-1", bill_date=self.last,
            status=Bill.STATUS_DRAFT)
        self.assertIn("1 tagihan supplier masih draft", self.todo("purchases"))

    def test_locking_from_the_page_finishes_the_month(self):
        page = self.client.get(self.url)
        self.assertContains(page, "Kunci bulan")
        self.assertContains(page, f'value="{self.last:%Y-%m-%d}"')
        answer = self.client.post(reverse("merchant-ledger-lock"), {"locked_through": f"{self.last:%Y-%m-%d}",
            "next": "month"})
        self.assertRedirects(answer, f"{self.url}?month={self.last:%Y-%m}")
        self.assertEqual(locked_through(self.store), self.last)
        self.assertTrue(self.step("lock")["done"])
        # An earlier month is locked with it; its lock button is gone, or pressing it would move the lock back.
        earlier = self.last.replace(day=1) - timedelta(days=1)
        for name in ("merchant-month-close", "merchant-year-close"):
            page = self.client.get(reverse(name), {"month": f"{earlier:%Y-%m}"})
            self.assertNotContains(page, 'name="locked_through"')

    def test_home_mentions_an_open_last_month_from_the_fifth_until_it_is_locked(self):
        def shown(today):
            return any("bulan belum ditutup" in item["label"] for item in todo_items(self.store, today, self.owner))
        after = self.last + timedelta(days=1)
        self.assertFalse(shown(after.replace(day=10)))                   # nothing was recorded that month
        invoice = self.invoice(kabel=1)
        JournalEntry.objects.filter(source_type="invoice", source_id=str(invoice.pk)).update(date=self.last)
        self.assertFalse(shown(after.replace(day=4)))
        self.assertTrue(shown(after.replace(day=5)))
        LedgerLock.objects.create(store=self.store, locked_through=self.last, locked_by=self.owner)
        self.assertFalse(shown(after.replace(day=10)))

    def test_every_page_of_the_books_has_help(self):
        # The online shop's own pages are switched off; the short list below needs no words.
        skip = {"Toko online", "Promosi"}
        plain = {"Rekap produksi", "Saldo pembayaran Patuhdata", "Stok per channel", "Pembeli marketplace", "Pembayaran",
            "Pengiriman", "WhatsApp", "Integrasi", "API", "Pelacakan & pixel", "Jadwal & pre-order", "Broadcast"}
        missing = [link.label for _title, groups in NAV for group in groups if group.label not in skip
            for link in group.links if link.label not in PAGE_HELP and link.label not in plain]
        self.assertEqual(missing, [])

    def test_a_running_month_cannot_be_locked_and_a_reader_gets_no_button(self):
        page = self.client.get(self.url, {"month": f"{self.today:%Y-%m}"})
        self.assertContains(page, "belum berakhir")
        self.assertNotContains(page, 'name="locked_through"')
        reader = User.objects.create_user("mc-reader")
        StoreStaff.objects.create(store=self.store, user=reader, role="accountant")
        self.client.force_login(reader)
        page = self.client.get(self.url)
        self.assertEqual(page.status_code, 200)
        self.assertNotContains(page, 'name="locked_through"')


class QuickChecksTests(Base):
    """The checks ask the database the same number of questions for 3 invoices and sizes as for 15."""

    def count(self, name):
        with CaptureQueriesContext(connection) as captured:
            self.assertEqual(self.client.get(reverse(name)).status_code, 200)
        return len(captured.captured_queries)

    def test_no_query_per_invoice_or_size(self):
        self.client.force_login(self.owner)
        shoe = Product.objects.create(store=self.store, name="Sepatu", slug="sepatu-mc", sku="MC", price=100_000,
            cost_price=60_000)
        names = ("merchant-books-checks", "merchant-month-close", "merchant-recon-center", "merchant-sales-recon")

        def more(first, last):
            for n in range(first, last):
                ProductVariant.objects.create(product=shoe, name=f"Hitam / {n}", sku=f"MC-{n}")
                self.invoice(kabel=1)
        more(1, 4)
        few = {name: self.count(name) for name in names}
        more(4, 16)
        for name, before in few.items():
            self.assertLessEqual(self.count(name), before + 3, name)

    def test_the_audit_still_names_the_item_that_is_off(self):
        shoe = Product.objects.create(store=self.store, name="Sepatu", slug="sepatu-mc", sku="MC", price=100_000,
            cost_price=60_000)
        size = ProductVariant.objects.create(product=shoe, name="Hitam / 40", sku="MC-40")
        before = len(stock_audit(self.store))
        ProductVariant.objects.filter(pk=size.pk).update(stock=7)      # changed behind the movements' back
        found = [row for row in stock_audit(self.store) if row[0] == size]
        self.assertEqual((found, len(stock_audit(self.store))), ([(size, 7, 0)], before + 1))
