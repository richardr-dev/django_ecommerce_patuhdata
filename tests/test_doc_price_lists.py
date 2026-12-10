"""Quotes, recurring invoices and sales orders price a picked product for the chosen customer, the way the invoice
form does (2026-12-10). Before, picking a product filled the catalog price into the box, so the customer's price list
(applied by the server only to a blank price) never reached a quote made on screen.

Worked example: Kabel retail Rp100.000. List "Grosir" sets Kabel at Rp85.000; list "Diskon" has no row and 7,5% off,
so Kabel is Rp92.500. A size with its own row on Grosir takes that row before the product's."""
import json
from decimal import Decimal

from django.urls import reverse
from test_sales_docs import Base

from apps.catalog.models import PriceList, PriceListItem, ProductVariant
from apps.tax.pricing import list_price
from apps.tax.sales_views import _goods_items


class DocPriceListTests(Base):
    def setUp(self):
        super().setUp()
        self.grosir = PriceList.objects.create(store=self.store, name="Grosir")
        PriceListItem.objects.create(price_list=self.grosir, product=self.kabel, price=Decimal(85_000))
        self.diskon = PriceList.objects.create(store=self.store, name="Diskon", discount_percent=Decimal("7.5"))
        self.customer.price_list = self.grosir
        self.customer.save(update_fields=["price_list"])

    def test_each_item_carries_the_prices_the_lists_set(self):
        kabel = next(item for item in _goods_items(self.store) if item["id"] == str(self.kabel.pk))
        self.assertEqual(json.loads(kabel["lists"]), {str(self.grosir.pk): "85000"})
        self.assertEqual(list_price(self.diskon, self.kabel), Decimal(92_500))   # what the script computes: half up

    def test_a_size_takes_its_own_row_before_its_products(self):
        size = ProductVariant.objects.create(product=self.lampu, name="Putih", sku="LMP-W", price=Decimal(50_000))
        PriceListItem.objects.create(price_list=self.grosir, product=self.lampu, price=Decimal(40_000))
        PriceListItem.objects.create(price_list=self.grosir, product=self.lampu, variant=size, price=Decimal(45_000))
        entry = next(item for item in _goods_items(self.store) if item["id"] == f"v{size.pk}")
        self.assertEqual(json.loads(entry["lists"]), {str(self.grosir.pk): "45000"})
        self.assertEqual(list_price(self.grosir, self.lampu, size), Decimal(45_000))

    def test_the_forms_carry_the_lists_and_the_customers_list(self):
        self.client.force_login(self.owner)
        for name in ("merchant-quote-new", "merchant-sales-order-new", "merchant-recurring-new"):
            page = self.client.get(reverse(name))
            self.assertEqual(page.status_code, 200, name)
            html = page.content.decode()
            self.assertIn('id="doc-price-lists"', html, name)
            self.assertIn(f'data-list="{self.grosir.pk}"', html, name)
            self.assertIn("&quot;85000&quot;", html, name)
            self.assertEqual(page.context["price_lists"][str(self.diskon.pk)]["discount"], "7.50")
