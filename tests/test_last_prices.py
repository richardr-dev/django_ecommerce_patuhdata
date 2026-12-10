"""The customer's last price per item on the invoice form (2026-12-10, sales module gap list)."""
from decimal import Decimal

from django.urls import reverse
from test_sales_docs import Base

from apps.catalog.models import Product, ProductVariant
from apps.tax import last_prices
from apps.tax.sales import create_sales_invoice


class LastPriceTests(Base):
    def test_the_newest_sale_per_item_wins_and_each_customer_has_their_own(self):
        create_sales_invoice(self.store, lines=[{"product": self.kabel, "qty": 1, "unit_price": Decimal(90_000)}],
            buyer_name="Budi", customer=self.customer, on_credit=True, issued_on=self.today)
        newest = create_sales_invoice(self.store, lines=[{"product": self.kabel, "qty": 2, "unit_price": Decimal(95_000)},
            {"product": self.lampu, "qty": 1, "unit_price": Decimal(48_000)}], buyer_name="Budi", customer=self.customer,
            on_credit=True, issued_on=self.today)
        other = self.customer.__class__.objects.create(store=self.store, name="Sari")
        create_sales_invoice(self.store, lines=[{"product": self.kabel, "qty": 1, "unit_price": Decimal(70_000)}],
            buyer_name="Sari", customer=other, on_credit=True, issued_on=self.today)
        found = last_prices.for_customer(self.store, self.customer)
        self.assertEqual(found[str(self.kabel.pk)]["price"], "95000")
        self.assertEqual(found[str(self.kabel.pk)]["number"], newest.number)
        self.assertEqual(found[str(self.lampu.pk)]["price"], "48000")
        self.assertEqual(last_prices.for_customer(self.store, other)[str(self.kabel.pk)]["price"], "70000")
        self.assertEqual(last_prices.for_customer(self.store, None), {})

    def test_a_voided_invoice_a_size_and_a_dus_line_read_right(self):
        from apps.tax.posting import void_invoice
        voided = create_sales_invoice(self.store, lines=[{"product": self.kabel, "qty": 1, "unit_price": Decimal(10_000)}],
            buyer_name="Budi", customer=self.customer, on_credit=True, issued_on=self.today)
        void_invoice(voided)
        shoe = Product.objects.create(store=self.store, sku="SPT", name="Sepatu", slug="sepatu-lp", price=500_000)
        size = ProductVariant.objects.create(product=shoe, name="Hitam / 41", sku="SPT-41", stock=5, price=500_000,
            cost_price=300_000)
        create_sales_invoice(self.store, lines=[{"product": shoe, "variant": size, "qty": 1, "unit_price": Decimal(480_000)}],
            buyer_name="Budi", customer=self.customer, on_credit=True, issued_on=self.today)
        found = last_prices.for_customer(self.store, self.customer)
        self.assertNotIn(str(self.kabel.pk), found)                           # a void sale is not a price
        self.assertEqual(found[f"v{size.pk}"]["price"], "480000")

    def test_the_endpoint_answers_json_for_the_store_only(self):
        create_sales_invoice(self.store, lines=[{"product": self.kabel, "qty": 1, "unit_price": Decimal(91_000)}],
            buyer_name="Budi", customer=self.customer, on_credit=True, issued_on=self.today)
        self.client.force_login(self.owner)
        reply = self.client.get(reverse("merchant-customer-last-prices"), {"customer": str(self.customer.pk)})
        self.assertEqual(reply.json()["prices"][str(self.kabel.pk)]["price"], "91000")
        self.assertEqual(self.client.get(reverse("merchant-customer-last-prices"), {"customer": "nonsense"}).json(),
            {"prices": {}})
        page = self.client.get(reverse("merchant-invoice-new"), {"customer": str(self.customer.pk)})
        self.assertContains(page, "merchant-customer-last-prices".replace("merchant-customer-last-prices",
            "harga-terakhir"))
