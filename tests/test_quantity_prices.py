"""Harga grosir on the invoice, quotes, sales orders, the register and the sales Excel (2026-12-27: before, the tiers only
worked in the shop cart, which is switched off).

Worked example: Sepatu Rp100.000 (41, 42; 44 costs Rp120.000), from 12 units Rp90.000, from 24 units Rp80.000.
- 6 x 41 + 6 x 42 = 12 units: every one Rp90.000. 1 x 44 among 12: Rp108.000 (the same 10% off).
- Customer list Rp85.000: 12 units stay Rp85.000 (the lower one), 24 units Rp80.000.
- A mitra price and a price typed by hand never change, but their units count."""
from decimal import Decimal
from unittest.mock import patch

from django.urls import reverse
from test_pos import PosBase
from test_sales_docs import Base

from apps.catalog.models import (
    PriceList,
    PriceListItem,
    Product,
    ProductUnit,
    ProductVariant,
    WholesalePrice,
)
from apps.orders.stock import receive_goods, transfer_stock
from apps.pos import services as pos
from apps.settlements.models import ConsignmentPartner
from apps.shops.permissions import can
from apps.tax import invoice_batch
from apps.tax.models import Invoice, Quote

D = Decimal


def shoe(store):
    product = Product.objects.create(store=store, sku="SPT", name="Sepatu", slug="sepatu", price=D(100_000))
    sizes = [ProductVariant.objects.create(product=product, name=f"Hitam / {n}", sku=f"SPT-{n}", price=price)
        for n, price in ((41, D(100_000)), (42, None), (44, D(120_000)))]
    WholesalePrice.objects.create(product=product, min_quantity=12, price=D(90_000))
    WholesalePrice.objects.create(product=product, min_quantity=24, price=D(80_000))
    return product, *sizes


class DocumentTests(Base):
    def setUp(self):
        super().setUp()
        self.shoe, self.s41, self.s42, self.s44 = shoe(self.store)
        for size in (self.s41, self.s42, self.s44):
            receive_goods(store=self.store, product=self.shoe, variant=size, quantity=100, unit_cost=D(50_000))
        self.client.force_login(self.owner)

    def rows(self, *lines):
        """``(item, qty, typed price, unit)``"""
        lines = [(*line, "", "")[:4] for line in lines]
        return {"product[]": [f"v{item.pk}" for item, *_ in lines], "qty[]": [str(line[1]) for line in lines],
            "unit_price[]": [line[2] for line in lines], "unit[]": [line[3] for line in lines],
            "description[]": [""] * len(lines), "line_discount[]": [""] * len(lines)}

    def invoice(self, *lines, **extra):
        reply = self.client.post(reverse("merchant-invoice-new"), {"channel": "manual", "buyer_name": "Budi", "phone": "0812",
            "address": "Bandung", "discount": "0", "shipping": "0", **self.rows(*lines), **extra})
        self.assertEqual(reply.status_code, 302, getattr(reply, "context", None) and list(reply.context["messages"]))
        invoice = Invoice.objects.latest("created_at")
        return [(item.sku, int(item.quantity), item.unit_price) for item in invoice.items.order_by("pk")]

    def test_all_sizes_count_together(self):
        self.assertEqual(self.invoice((self.s41, 6), (self.s42, 5)), [("SPT-41", 6, D(100_000)), ("SPT-42", 5, D(100_000))])
        self.assertEqual(self.invoice((self.s41, 6), (self.s42, 5), (self.s44, 1)),
            [("SPT-41", 6, D(90_000)), ("SPT-42", 5, D(90_000)), ("SPT-44", 1, D(108_000))])
        self.assertEqual(self.invoice((self.s41, 24)), [("SPT-41", 24, D(80_000))])

    def test_a_typed_price_is_kept_and_its_units_count(self):
        self.assertEqual(self.invoice((self.s41, 11, "95000"), (self.s42, 1)),
            [("SPT-41", 11, D(95_000)), ("SPT-42", 1, D(90_000))])

    def test_the_lower_of_the_customers_list_and_the_quantity_price(self):
        grosir = PriceList.objects.create(store=self.store, name="Langganan")
        PriceListItem.objects.create(price_list=grosir, product=self.shoe, price=D(85_000))
        self.customer.price_list = grosir
        self.customer.save(update_fields=["price_list"])
        buyer = {"customer_id": str(self.customer.pk)}
        self.assertEqual(self.invoice((self.s41, 12), **buyer)[0][2], D(85_000))
        self.assertEqual(self.invoice((self.s41, 24), **buyer)[0][2], D(80_000))

    def test_a_mitra_price_never_changes(self):
        self.shoe.ab_shop_price = D(95_000)
        self.shoe.save(update_fields=["ab_shop_price"])
        mitra = ConsignmentPartner.objects.create(store=self.store, name="ABShop")
        self.assertEqual(self.invoice((self.s41, 24), partner_id=str(mitra.pk))[0][2], D(95_000))

    def test_a_dus_counts_its_pieces(self):
        ProductUnit.objects.create(product=self.shoe, name="dus", factor=12)
        self.assertEqual(self.invoice((self.s41, 1, "", "dus")), [("SPT-41", 1, D(1_080_000))])    # 12 x 90.000

    def test_quotes_and_the_browser_get_the_same_prices(self):
        self.client.post(reverse("merchant-quote-new"), {"buyer_name": "Budi", **self.rows((self.s41, 7), (self.s44, 5))})
        self.assertEqual(sorted(line.unit_price for line in Quote.objects.get().items.all()), [D(90_000), D(108_000)])
        catalog = {row["id"]: row for row in self.client.get(reverse("merchant-invoice-new")).context["catalog"]}
        self.assertEqual(catalog[f"v{self.s44.pk}"]["tiers"], [[12, 108_000.0], [24, 96_000.0]])
        self.assertContains(self.client.get(reverse("merchant-quote-new")), "[[12, 108000.0], [24, 96000.0]]")

    def test_the_excel_with_an_empty_price(self):
        for price, wanted in (("", D(90_000)), ("97000", D(97_000))):
            plan = invoice_batch.for_customers(self.store, [self.customer], items=[("SPT-41", "12", price, "")],
                issued_on=self.today)[0]
            self.assertEqual((plan.errors, plan.lines[0]["unit_price"]), ([], wanted))

    def test_the_product_page_saves_them(self):
        page = self.client.get(reverse("merchant-entity-edit", args=["products", self.kabel.pk]))
        self.assertContains(page, "Harga grosir")
        self.assertContains(page, 'name="wholesale_min_1"')


class RegisterTests(PosBase):
    def setUp(self):
        super().setUp()
        self.shoe, self.s41, self.s42, self.s44 = shoe(self.store)
        for size in (self.s41, self.s42):
            receive_goods(store=self.store, product=self.shoe, variant=size, quantity=40, unit_cost=D(50_000),
                warehouse=self.gudang)
            transfer_stock(store=self.store, product=self.shoe, variant=size, quantity=30, source=self.gudang,
                target=self.outlet)
        self.open()

    def test_the_cashier_sells_at_the_quantity_price(self):
        """The price is the shelf price of that quantity: a cashier needs no manager for it, also from an offline receipt."""
        with patch("apps.pos.services.permissions.can", lambda user, store, key: key != "pos.discount_override" and can(user, store, key)):
            sale = self.sell(lines=[{"variant": self.s41, "qty": 6, "unit_price": 90_000}, {"variant": self.s42, "qty": 6}],
                tenders=[{"method": "cash", "amount": 1_080_000}])
            self.assertEqual({line["price"] for line in sale.cart}, {"90000.00"} if "." in sale.cart[0]["price"] else {"90000"})
            with self.assertRaisesMessage(pos.PosError, "berbeda dari harga jual"):
                self.sell(lines=[{"variant": self.s41, "qty": 1, "unit_price": 90_000}],
                    tenders=[{"method": "cash", "amount": 90_000}])

    def test_a_size_swapped_later_costs_nothing(self):
        sale = self.sell(lines=[{"variant": self.s41, "qty": 12}], tenders=[{"method": "cash", "amount": 1_080_000}])
        new = pos.exchange_sale(sale, actor=self.owner, item=sale.invoice.items.get().pk, quantity=1,
            replacement_code="SPT-42")
        self.assertEqual((new.change, new.total), (0, D(90_000)))

    def test_the_screen_gets_the_tiers(self):
        item = next(row for row in pos.catalog(self.store, self.outlet) if row["id"] == f"v{self.s41.pk}")
        self.assertEqual((item["pid"], item["tiers"]), (self.shoe.pk, [[12, 90_000.0], [24, 80_000.0]]))
