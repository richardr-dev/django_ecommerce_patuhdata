"""Penukaran: reachable from Retur & penukaran and Buat baru, the invoice dialog offers the other sizes of the same
product grouped by varian, and a replacement size may go into stok minus when the company allows it."""
from decimal import Decimal

from django.urls import reverse
from test_sales_docs import Base

from apps.catalog import variant_groups as vg
from apps.catalog.models import Product
from apps.orders.models import ReturnRequest, StockDeficit
from apps.tax import returns
from apps.tax.exchanges import exchange_line
from apps.tax.sales import create_sales_invoice


class ExchangeFlowTests(Base):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.owner)
        self.shoe = Product.objects.create(store=self.store, sku="ZX", name="Zenko X", slug="zenko-xf", price=100_000,
            cost_price=Decimal(60_000))
        self.black = vg.create_group(self.shoe, name="Black", sizes=["41", "42"],
            size_skus={"41": "ZX-BLK-41", "42": "ZX-BLK-42"})
        self.white = vg.create_group(self.shoe, name="White", sizes=["41"], size_skus={"41": "ZX-WHT-41"})
        self.b41 = self.black.sizes.get(sku="ZX-BLK-41")
        self.store.allow_negative_stock = True
        self.store.save(update_fields=["allow_negative_stock"])
        self.invoice = create_sales_invoice(self.store, lines=[{"variant": self.b41, "qty": 1, "unit_price": 100_000}],
            buyer_name="Budi", on_credit=True, actor=self.owner)

    def test_entry_points_and_the_grouped_chooser(self):
        page = self.client.get(reverse("merchant-returns"))
        self.assertContains(page, 'data-open="ret-start"', count=1)   # one "Retur / tukar" button
        self.assertContains(page, 'name="jenis" value="tukar"')
        reply = self.client.get(reverse("merchant-return-start"), {"q": self.invoice.number, "jenis": "tukar"})
        self.assertRedirects(reply, reverse("merchant-invoice-detail", args=[self.invoice.pk]) + "?tukar=1",
            fetch_redirect_response=False)
        detail = self.client.get(reverse("merchant-invoice-detail", args=[self.invoice.pk]) + "?tukar=1")
        self.assertContains(detail, 'data-swap-form')
        self.assertContains(detail, "data-autoopen")
        self.assertContains(detail, '<optgroup label="Black">')
        self.assertContains(detail, '<option value="ZX-WHT-41">White · 41')

    def test_invoice_exchange_to_a_size_with_no_stock_goes_into_minus(self):
        item = self.invoice.items.get()
        swap = exchange_line(self.invoice, item=item, quantity=1, replacement_code="ZX-WHT-41", actor=self.owner)
        white41 = self.white.sizes.get()
        self.assertEqual(swap.replacement_variant, white41)
        self.assertEqual(white41.stock_shown, -1)

    def test_return_exchange_follows_the_stok_minus_rule(self):
        line = self.invoice.order.items.get()
        ret = ReturnRequest.objects.create(order=self.invoice.order, order_item=line, request_type="exchange",
            status="inspected", condition="good", original_variant=self.b41)
        b42 = self.black.sizes.get(sku="ZX-BLK-42")
        self.store.allow_negative_stock = False
        self.store.save(update_fields=["allow_negative_stock"])
        with self.assertRaisesMessage(returns.ReturnError, "izinkan stok minus"):
            returns.settle_exchange(ret, replacement_variant=b42, actor=self.owner)
        self.store.allow_negative_stock = True
        self.store.save(update_fields=["allow_negative_stock"])
        returns.settle_exchange(ret, replacement_variant=b42, actor=self.owner)
        ret.refresh_from_db()
        self.assertEqual(ret.status, "replacement_sent")
        self.assertEqual(StockDeficit.objects.get(variant=b42).quantity, 1)
        b42.refresh_from_db()
        self.assertEqual(b42.stock_shown, -1)


class OnePageTests(ExchangeFlowTests):
    def test_returns_and_exchanges_share_one_list(self):
        item = self.invoice.items.get()
        swap = exchange_line(self.invoice, item=item, quantity=1, replacement_code="ZX-WHT-41", actor=self.owner)
        line = self.invoice.order.items.get()
        ReturnRequest.objects.create(order=self.invoice.order, order_item=line, request_type="return_refund",
            status="requested")
        url = reverse("merchant-returns")
        page = self.client.get(url)
        self.assertContains(page, swap.credit_note.number)
        self.assertContains(page, "ZX-WHT-41")
        self.assertEqual(page.context["page_obj"].paginator.count, 2)
        only_swaps = self.client.get(url, {"type": "invoice_exchange"})
        self.assertEqual(only_swaps.context["page_obj"].paginator.count, 1)
        only_returns = self.client.get(url, {"status": "requested"})
        self.assertEqual(only_returns.context["page_obj"].paginator.count, 1)
        self.assertEqual(page.context["counts"]["completed"], 1)
