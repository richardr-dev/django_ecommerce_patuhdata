"""A recurring invoice may repeat a size (variant) of a product: each run takes that size's stock at its cost."""
from decimal import Decimal

from test_sales_docs import Base

from apps.catalog.models import Product, ProductVariant
from apps.tax import recurring
from apps.tax.models import RecurringInvoice


class RecurringVariantTests(Base):
    def test_each_run_sells_the_size_and_takes_its_stock(self):
        shoe = Product.objects.create(store=self.store, sku="SPT", name="Sepatu", slug="sepatu-rec", price=500_000)
        size = ProductVariant.objects.create(product=shoe, name="Hitam / 41", sku="SPT-41", stock=5, price=500_000,
            cost_price=300_000)
        template = recurring.save_recurring(self.store, name="Langganan sepatu", buyer_name="Budi", customer=self.customer,
            interval="month", next_run=self.today,
            lines=[{"product": shoe, "variant": size, "qty": 2, "unit_price": Decimal(500_000)}])
        self.assertEqual(template.items.get().variant, size)
        recurring.run_due(self.today)
        invoice = RecurringInvoice.objects.get(pk=template.pk).history.get().invoice
        size.refresh_from_db()
        self.assertEqual(size.stock, 3)                                           # 5 - 2: the size's own stock moved
        item = invoice.items.get()
        self.assertEqual((item.variant, item.quantity), (size, 2))
        recurring.run_due(self.today)                                             # the worker twice issues nothing twice
        size.refresh_from_db()
        self.assertEqual(size.stock, 3)
