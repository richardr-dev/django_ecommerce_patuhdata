"""Row-level security between companies (apps/shops/rls.py). PostgreSQL only; needs a login that may create roles."""
from datetime import date

from django.contrib.auth.models import User
from django.db import ProgrammingError, connection, transaction
from django.http import HttpResponse
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse

from apps.accounting.models import (
    BankAccount,
    Bill,
    BillItem,
    BillPayment,
    Employee,
    JournalEntry,
    JournalLine,
    PurchaseOrder,
    Supplier,
)
from apps.catalog.models import InventoryLevel, Product, ProductVariant, Warehouse
from apps.channels.models import SalesChannel
from apps.integrations.models import StorePaymentSettings
from apps.shops import rls
from apps.shops.models import Customer, PlatformLog, StoreStaff
from apps.shops.provisioning import install
from apps.tax.models import Invoice, InvoiceItem, InvoicePayment
from apps.tax.sales import create_sales_invoice
from apps.tax.services import record_payment


def _may_create_roles():
    if connection.vendor != "postgresql":
        return False
    with connection.cursor() as cursor:
        cursor.execute("SELECT rolsuper FROM pg_roles WHERE rolname = current_user")
        return cursor.fetchone()[0]


class KonsolPageTests(TestCase):
    def test_the_page_is_the_platform_owners_only_and_has_no_switch(self):
        url = reverse("platform-data-security")
        self.client.force_login(User.objects.create_user("biasa", password="x"))
        self.assertEqual(self.client.get(url).status_code, 302)
        self.client.force_login(User.objects.create_superuser("partner", "p@example.com", "x"))
        page = self.client.get(url)
        self.assertContains(page, "Keamanan data")
        self.assertContains(page, "tax_invoice")
        self.assertNotContains(page, "Matikan")


class IsolationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.skip = not _may_create_roles()
        if cls.skip:
            return
        rls.enable()
        cls.a = cls._company("Alfa", "alfa")
        cls.b = cls._company("Beta", "beta")

    @staticmethod
    def _company(name, slug):
        made = install(store_name=name, slug=slug, owner_name=name, owner_email=f"{slug}@example.com")
        store = made["store"]
        Customer.objects.create(store=store, name=f"Pelanggan {name}")
        invoice = create_sales_invoice(store, buyer_name=f"Pembeli {name}", issued_on=date.today(), on_credit=True,
            lines=[{"product": None, "description": "Jasa", "qty": 1, "unit_price": 100_000}])
        record_payment(invoice, 40_000, date.today(), "transfer")
        bill = Bill.objects.create(store=store, supplier=Supplier.objects.create(store=store, name=f"Supplier {name}"),
            number=f"T-{slug}", bill_date=date.today(), subtotal=1000, total=1000)
        BillItem.objects.create(bill=bill, description="Kardus", quantity=1, unit_price=1000, line_total=1000)
        BillPayment.objects.create(bill=bill, amount=400, paid_on=date.today())
        return store

    def setUp(self):
        if self.skip:
            self.skipTest("needs PostgreSQL and a superuser login")
        switched = override_settings(RLS_ENABLED=True)
        switched.enable()
        self.addCleanup(switched.disable)

    MODELS = [Invoice, Customer, JournalEntry, Bill, BankAccount, InvoiceItem, InvoicePayment, JournalLine, BillItem,
        BillPayment]

    def test_a_query_without_its_company_filter_sees_only_the_active_company(self):
        for model in self.MODELS:
            with self.subTest(model.__name__):
                path = rls.company_path(model)
                owner = dict(model.objects.values_list("pk", path))          # read before the guard
                self.assertEqual(set(owner.values()), {self.a.pk, self.b.pk})
                with rls.guard([self.a.pk]):
                    self.assertEqual({pk for pk in model.objects.values_list("pk", flat=True)},
                        {pk for pk, store in owner.items() if store == self.a.pk})
                with rls.guard():      # no company: nothing
                    self.assertFalse(model.objects.exists())

    def test_every_protected_table_shows_exactly_the_active_companys_rows(self):
        """Suppliers, employees, orders, credit notes...: whatever this data holds, on every table in the list."""
        for store in (self.a, self.b):
            Employee.objects.create(store=store, name=f"Karyawan {store.name}")
        self.assertEqual(len(rls.models()), len(rls.TABLES) + len(rls.CHILDREN))
        filled = set()
        for model in rls.models():
            with self.subTest(model.__name__):
                owner = dict(model.objects.values_list("pk", rls.company_path(model)))
                filled |= {model.__name__} if set(owner.values()) == {self.a.pk, self.b.pk} else set()
                for store in (self.a, self.b):
                    with rls.guard([store.pk]):
                        self.assertEqual(set(model.objects.values_list("pk", flat=True)),
                            {pk for pk, owned_by in owner.items() if owned_by == store.pk})
                with rls.guard():
                    self.assertFalse(model.objects.exists())
        self.assertLessEqual({"Order", "Supplier", "Employee", "InvoiceItem", "JournalLine"}, filled)

    def test_products_stock_and_stored_keys_stay_with_their_company(self):
        rows = {}
        for store in (self.a, self.b):
            shelf = Warehouse.objects.filter(store=store).first()
            product = Product.objects.create(store=store, sku="SAMA-1", name=f"Sepatu {store.name}", slug="sama-1",
                price=100_000, cost_price=60_000)
            size = ProductVariant.objects.create(product=product, sku="SAMA-1-41", name="Hitam / 41", price=100_000)
            level = InventoryLevel.objects.create(warehouse=shelf, product=product, on_hand=0)
            order = PurchaseOrder.objects.create(store=store, supplier=Supplier.objects.get(store=store),
                number="PO-1", order_date=date.today())
            channel = SalesChannel.objects.create(store=store, name="Shopee", platform="shopee")
            keys, _ = StorePaymentSettings.objects.get_or_create(store=store)
            rows[store.pk] = [product, size, level, order, channel, keys]
        with rls.guard([self.a.pk]):
            for mine, theirs in zip(rows[self.a.pk], rows[self.b.pk], strict=True):
                with self.subTest(type(mine).__name__):
                    self.assertTrue(type(mine).objects.filter(pk=mine.pk).exists())
                    self.assertFalse(type(theirs).objects.filter(pk=theirs.pk).exists())
            self.assertEqual(Product.objects.get(sku="SAMA-1").name, "Sepatu Alfa")   # the same SKU in both
            with self.assertRaises(ProgrammingError), transaction.atomic():         # a size on Beta's product
                ProductVariant.objects.bulk_create([ProductVariant(product=rows[self.b.pk][0], sku="X", name="X", price=1)])
            with self.assertRaises(ProgrammingError), transaction.atomic():         # stock in Beta's warehouse
                InventoryLevel.objects.bulk_create([InventoryLevel(warehouse=rows[self.b.pk][2].warehouse,
                    product=rows[self.a.pk][0], on_hand=0)])

    def test_import_queues_returns_and_campaigns_stay_with_their_company(self):
        """The tables added on 2026-12-24: queued buyer data, return requests, fee tables, campaigns, claims."""
        from django.utils import timezone

        from apps.accounting.models import Account, MarketplaceAdjustment
        from apps.catalog.models import Category
        from apps.channels.models import (
            MarketplaceCategoryFee,
            MarketplaceFeeProfile,
            MarketplaceFlashSale,
            MarketplaceFlashSaleItem,
            OrderImportJob,
            UnmappedSku,
        )
        from apps.orders.models import Order, OrderItem, ReturnRequest
        from apps.tax.models import InvoiceBatchJob
        rows, now = {}, timezone.now()
        for store in (self.a, self.b):
            channel = SalesChannel.objects.create(store=store, name="Shopee", platform="shopee")
            product = Product.objects.create(store=store, sku="KMP", name="Kampanye", slug="kmp", price=1000)
            category = Category.objects.create(store=store, name="Sepatu", slug="sepatu")
            order = Order.objects.filter(store=store).first()
            item = OrderItem.objects.create(order=order, product=product, name="Kampanye", sku="KMP", unit_price=1000,
                quantity=1, line_total=1000)
            sale = MarketplaceFlashSale.objects.create(store=store, channel=channel, name="12.12", starts_at=now, ends_at=now)
            rows[store.pk] = [OrderImportJob.objects.create(store=store, channel=channel, orders=[{"buyer": "x"}]),
                UnmappedSku.objects.create(store=store, channel=channel, sku="X"),
                MarketplaceFeeProfile.objects.create(store=store, platform="shopee"),
                MarketplaceCategoryFee.objects.create(store=store, platform="shopee", category=category, admin_pct=1),
                sale, MarketplaceFlashSaleItem.objects.create(flash_sale=sale, product=product, flash_price=900, quota=1),
                MarketplaceAdjustment.objects.create(store=store, provider="shopee", kind="charge",
                    account=Account.objects.get(store=store, code="6130"),
                    amount=1000, date=date.today(), description="Ongkir"),
                InvoiceBatchJob.objects.create(store=store, rows="R-1;Budi"),
                ReturnRequest.objects.create(order=order, order_item=item, quantity=1, reason="defective")]
        self.assertEqual(len(rows[self.a.pk]), 9)
        with rls.guard([self.a.pk]):
            for mine, theirs in zip(rows[self.a.pk], rows[self.b.pk], strict=True):
                with self.subTest(type(mine).__name__):
                    self.assertTrue(type(mine).objects.filter(pk=mine.pk).exists())
                    self.assertFalse(type(theirs).objects.filter(pk=theirs.pk).exists())

    def test_every_rule_reaches_a_company_and_has_a_name(self):
        tables = [model._meta.db_table for model in rls.models()]
        self.assertEqual(len(tables), len(set(tables)))
        for model in rls.models():
            with self.subTest(model.__name__):
                self.assertIn(model.__name__, rls.LABELS)
                parent = rls.PARENT.get(model.__name__)
                field = model._meta.get_field(parent or "store")
                self.assertFalse(field.null)            # an empty one would hide the row from its own company
                if parent:
                    self.assertIn(field.related_model, rls.models())

    def test_another_companys_row_cannot_be_changed_deleted_or_written(self):
        other = Customer.objects.get(store=self.b, name="Pelanggan Beta")
        with rls.guard([self.a.pk]):
            self.assertEqual(Customer.objects.filter(pk=other.pk).update(name="diubah"), 0)
            self.assertEqual(Customer.objects.filter(pk=other.pk).delete()[0], 0)
            with self.assertRaises(ProgrammingError), transaction.atomic():
                Customer.objects.create(store=self.b, name="Selundupan")
            mine = Customer.objects.get(name="Pelanggan Alfa")
            with self.assertRaises(ProgrammingError), transaction.atomic():      # nor handed over
                Customer.objects.filter(pk=mine.pk).update(store=self.b)
            Customer.objects.create(store=self.a, name="Baru")                    # its own: as usual
        other.refresh_from_db()
        self.assertEqual(other.name, "Pelanggan Beta")

    def test_lines_and_payments_follow_their_document(self):
        theirs = InvoiceItem.objects.get(invoice__store=self.b)
        invoice, mine = Invoice.objects.get(store=self.b), Invoice.objects.get(store=self.a)
        with rls.guard([self.a.pk]):
            self.assertEqual(InvoiceItem.objects.filter(pk=theirs.pk).update(description="diubah"), 0)
            self.assertEqual(InvoicePayment.objects.filter(invoice_id=invoice.pk).delete()[0], 0)
            line = InvoiceItem.objects.get()
            with self.assertRaises(ProgrammingError), transaction.atomic():      # a line on Beta's invoice
                InvoiceItem.objects.filter(pk=line.pk).update(invoice_id=invoice.pk)
            line.pk = None
            line._state.adding = True
            line.save()                                                           # one more on its own
            self.assertEqual(mine.items.count(), 2)
        self.assertEqual(invoice.items.get().description, theirs.description)

    def test_the_guard_ends_with_the_request_even_after_an_error(self):
        def role():
            with connection.cursor() as cursor:
                cursor.execute("SELECT current_user, current_setting('app.companies', true)")
                return cursor.fetchone()
        normal = role()[0]
        seen = []
        request = RequestFactory().get("/books/invoices/")
        request.user = self.a.owner

        def page(_request):
            rls.narrow(self.a)
            seen.append(role())
            raise RuntimeError("galat")
        with self.assertRaises(RuntimeError):
            rls.RowSecurityMiddleware(page)(request)
        self.assertEqual(seen, [(rls.ROLE, str(self.a.pk))])
        self.assertEqual(role(), (normal, ""))

        konsol = RequestFactory().get("/platform/")
        konsol.user = self.a.owner
        rls.RowSecurityMiddleware(lambda _r: seen.append(role()) or HttpResponse())(konsol)
        self.assertEqual(seen[-1][0], normal)

    def test_someone_with_two_companies_works_in_one_at_a_time(self):
        """The person may open both; while Alfa is open, Beta's rows are out of reach."""
        StoreStaff.objects.create(store=self.b, user=self.a.owner, role="admin")
        self.client.force_login(self.a.owner)
        for store, other in ((self.a, self.b), (self.b, self.a)):
            page = self.client.get(reverse("merchant-sales-invoices"), {"store": store.pk})
            self.assertContains(page, f"Pembeli {store.name}")
            self.assertNotContains(page, f"Pembeli {other.name}")
        both = self.client.get(reverse("merchant-portfolio"))       # the one page that means to read several
        self.assertEqual({r.store.pk for r in both.context["p"]["rows"]}, {self.a.pk, self.b.pk})
        self.assertTrue(all(r.cash is not None for r in both.context["p"]["rows"]))

    def test_the_start_of_the_container_installs_the_rules_once(self):
        self.assertFalse(rls.ensure())                                  # in place: nothing locked
        with connection.cursor() as cursor:
            cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
            cursor.execute(f"COMMENT ON POLICY {rls.POLICY} ON tax_invoice IS 'an older rule'")
        self.assertTrue(rls.ensure())
        rls.disable()
        self.assertTrue(rls.ensure())
        self.assertTrue(rls.status()["ready"])
        self.assertFalse(rls.ensure())

    def test_the_superadmin_sees_every_company_on_the_konsol_and_none_in_the_books(self):
        admin = User.objects.create_superuser("partner", "p@example.com", "x")
        self.client.force_login(admin)
        page = self.client.get(reverse("platform-companies"))
        self.assertContains(page, "Alfa")
        self.assertContains(page, "Beta")
        books = reverse("merchant-sales-invoices")
        self.assertNotEqual(self.client.get(books, {"store": self.b.pk}).status_code, 200)
        StoreStaff.objects.create(store=self.a, user=admin, role="admin")      # what Akses partner opens
        page = self.client.get(books, {"store": self.b.pk})
        self.assertContains(page, "Pembeli Alfa")
        self.assertNotContains(page, "Pembeli Beta")

    def test_the_konsol_test_passes_and_notices_a_missing_rule(self):
        self.client.force_login(User.objects.create_superuser("partner", "p@example.com", "x"))
        url = reverse("platform-data-security")
        before = list(Invoice.objects.order_by("pk").values())
        self.assertContains(self.client.post(url, follow=True), "Uji pemisahan lulus")
        self.assertEqual(list(Invoice.objects.order_by("pk").values()), before)
        self.assertEqual(PlatformLog.objects.filter(action="system.rls_tested").count(), 1)
        self.assertTrue(rls.status()["ready"])
        with connection.cursor() as cursor:      # a rule that lets everyone in
            cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")   # this test's own rows wait on checks that block ALTER
            cursor.execute(f"CREATE POLICY bocor ON tax_invoice TO {rls.ROLE} USING (true)")
        self.assertContains(self.client.post(url, follow=True), "Uji pemisahan GAGAL")
        rls.disable()
        self.assertFalse(rls.status()["ready"])
        self.assertContains(self.client.post(url, follow=True), "belum lengkap terpasang")
