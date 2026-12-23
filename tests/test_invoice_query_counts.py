"""The invoice list and receivables run a fixed number of queries, however many invoices are on the page."""
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from test_sales_docs import Base

from apps.accounting.views_receipts import _receipt_catalog
from apps.catalog.models import Product, ProductVariant
from apps.shops.models import Store
from apps.tax.invoice_form_views import _catalog
from apps.tax.sales import create_sales_invoice


class InvoiceListQueryTests(Base):
    def queries(self, name):
        with CaptureQueriesContext(connection) as captured:
            self.assertEqual(self.client.get(reverse(name)).status_code, 200)
        return len(captured.captured_queries)

    def test_no_query_per_row(self):
        self.client.force_login(self.owner)
        for _ in range(3):
            self.invoice(kabel=1)
        few = {name: self.queries(name) for name in ("merchant-sales-invoices", "merchant-receivables")}
        for _ in range(12):
            self.invoice(kabel=1)
        for name, count in few.items():
            self.assertLessEqual(self.queries(name), count + 2, name)


class PickerQueryTests(Base):
    """The forms that list every size ask the database the same number of questions for 3 sizes as for 40."""
    PAGES = ("merchant-invoice-new", "merchant-goods-receipt-new", "merchant-quote-new")

    def sizes(self, first, last):
        for n in range(first, last):
            ProductVariant.objects.create(product=self.shoe, name=f"Hitam / {n}", sku=f"SHOE-{n}")   # no price of its own

    def test_no_query_per_size_and_a_size_sold_short_still_shows_minus(self):
        self.client.force_login(self.owner)
        self.shoe = Product.objects.create(store=self.store, name="Sepatu", slug="sepatu-q", sku="SHOE", price=100_000,
            cost_price=60_000, ab_shop_price=80_000)
        self.sizes(36, 39)
        count = {name: self.count(name) for name in self.PAGES}
        self.sizes(39, 76)
        for name, few in count.items():
            self.assertLessEqual(self.count(name), few + 2, name)
        Store.objects.filter(pk=self.store.pk).update(allow_negative_stock=True)
        self.store.refresh_from_db()
        size = ProductVariant.objects.get(sku="SHOE-40")
        create_sales_invoice(self.store, buyer_name="Budi", issued_on=timezone.localdate(), actor=self.owner,
            on_credit=True, lines=[{"product": self.shoe, "variant": size, "qty": 2, "unit_price": 100_000}])
        shown = {row["id"]: row["stock"] for row in _catalog(self.store)}
        self.assertEqual((shown[f"v{size.pk}"], size.available_shown), (-2, -2))
        self.assertEqual({row["sku"]: row["stock"] for row in _receipt_catalog(self.store)}["SHOE-40"], -2)

    def count(self, name):
        with CaptureQueriesContext(connection) as captured:
            self.assertEqual(self.client.get(reverse(name)).status_code, 200)
        return len(captured.captured_queries)
