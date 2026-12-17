"""Sizes at the kasir (2026-12-17, user: "it will all be connected to the warehouse inventory to the pos retail").

Worked example: Sepatu Lari sells in size 41 and 42 at Rp500.000 (cost Rp200.000). The warehouse receives 10 of each,
6 x 41 and 2 x 42 go to the outlet. The register sells by scanning the size: 2 x 41 leave the outlet's own row of
size 41 (Gudang keeps its 4), HPP Rp400.000 at the size's cost; selling 3 x 42 is refused (the outlet holds 2, the
warehouse's 8 do not count); a void puts the units back on the outlet's row; a refund restocks that size there."""
import json
from decimal import Decimal

from django.urls import reverse
from test_pos import PosBase, balance

from apps.accounting.ledger import COGS
from apps.catalog.models import Product, ProductVariant, SkuAlias
from apps.orders.stock import receive_goods, transfer_stock
from apps.orders.variant_stock import at
from apps.pos import services as pos
from apps.pos.models import PosSale

D = Decimal


class SizesAtTheKasirTests(PosBase):
    def setUp(self):
        super().setUp()
        self.shoe = Product.objects.create(store=self.store, sku="LARI", name="Sepatu Lari", slug="lari",
            price=D(500_000), cost_price=D(200_000))
        self.s41 = ProductVariant.objects.create(product=self.shoe, name="Hitam / 41", sku="LARI-41",
            barcode="2000000004101", price=D(500_000), cost_price=D(200_000))
        self.s42 = ProductVariant.objects.create(product=self.shoe, name="Hitam / 42", sku="LARI-42",
            price=D(500_000), cost_price=D(200_000))
        for size in (self.s41, self.s42):
            receive_goods(store=self.store, product=self.shoe, variant=size, quantity=10, unit_cost=D(200_000),
                warehouse=self.gudang)
        transfer_stock(store=self.store, product=self.shoe, variant=self.s41, quantity=6, source=self.gudang,
            target=self.outlet)
        transfer_stock(store=self.store, product=self.shoe, variant=self.s42, quantity=2, source=self.gudang,
            target=self.outlet)
        SkuAlias.objects.create(store=self.store, alias="L-42-OLD", product=self.shoe, variant=self.s42)
        self.shift = self.open()

    def test_the_register_lists_each_size_with_the_outlets_own_stock_and_its_codes(self):
        items = {item["sku"]: item for item in pos.catalog(self.store, self.outlet)}
        self.assertNotIn("LARI", items)                                   # never the parent of the sizes
        self.assertEqual((items["LARI-41"]["id"], items["LARI-41"]["variant"], items["LARI-41"]["stock"]),
            (f"v{self.s41.pk}", "Hitam / 41", 6))
        self.assertEqual(items["LARI-41"]["codes"], ["2000000004101"])
        self.assertEqual((items["LARI-42"]["stock"], items["LARI-42"]["codes"]), (2, ["l-42-old"]))   # aliases are kept lower case; the scan ignores case
        self.assertEqual(items["KBL"]["stock"], 20)                       # products without sizes as before

    def test_a_size_sells_from_the_outlets_row_and_books_its_cost(self):
        cogs = balance(self.store, COGS)
        sale = self.sell(lines=[{"variant": self.s41, "qty": 2}], tenders=[{"method": "cash", "amount": 1_000_000}])
        self.s41.refresh_from_db()
        self.assertEqual((at(self.s41, self.outlet), at(self.s41, self.gudang), self.s41.stock), (4, 4, 8))
        self.assertEqual(balance(self.store, COGS) - cogs, D(400_000))
        item = sale.invoice.items.get()
        self.assertEqual((item.variant_id, item.description), (self.s41.pk, "Sepatu Lari / Hitam / 41"))
        self.assertEqual((sale.cart[0]["name"], sale.cart[0]["sku"]), ("Sepatu Lari / Hitam / 41", "LARI-41"))

    def test_the_warehouse_units_do_not_count_at_the_outlet_and_the_parent_is_refused(self):
        with self.assertRaises(pos.PosError) as caught:
            self.sell(lines=[{"variant": self.s42, "qty": 3}], tenders=[{"method": "cash", "amount": 1_500_000}])
        self.assertIn("tersedia 2", str(caught.exception))
        with self.assertRaises(pos.PosError) as caught:
            self.sell(lines=[{"product": self.shoe, "qty": 1}], tenders=[{"method": "cash", "amount": 500_000}])
        self.assertIn("pilih ukurannya", str(caught.exception))
        self.assertEqual(at(self.s42, self.outlet), 2)

    def test_a_void_and_a_refund_put_the_size_back_on_the_outlet(self):
        sale = self.sell(lines=[{"variant": self.s41, "qty": 2}], tenders=[{"method": "cash", "amount": 1_000_000}])
        pos.void_sale(sale, actor=self.kasir)
        self.assertEqual(at(self.s41, self.outlet), 6)
        sale = self.sell(lines=[{"variant": self.s42, "qty": 2}], tenders=[{"method": "cash", "amount": 1_000_000}])
        self.assertEqual(at(self.s42, self.outlet), 0)
        item = sale.invoice.items.get()
        pos.refund_sale(sale, actor=self.owner, lines=[{"item": item.pk, "quantity": 1, "restock": True}])
        self.s42.refresh_from_db()
        self.assertEqual((at(self.s42, self.outlet), at(self.s42, self.gudang), self.s42.stock), (1, 8, 9))

    def test_the_selling_screen_posts_a_size_by_its_id(self):
        self.client.force_login(self.kasir)
        url = reverse("merchant-pos-sell", args=[self.register.pk])
        page = self.client.get(url)
        self.assertContains(page, "LARI-41")
        body = {"idem": "a1", "lines": [{"id": f"v{self.s41.pk}", "qty": 1}], "tenders": [{"method": "cash",
            "amount": 500_000}]}
        answer = self.client.post(url, json.dumps(body), content_type="application/json")
        self.assertEqual(answer.status_code, 200, answer.content)
        self.assertEqual(at(self.s41, self.outlet), 5)
        stock = {item["sku"]: item["stock"] for item in answer.json()["products"]}
        self.assertEqual(stock["LARI-41"], 5)                             # the screen's figures follow
        body["idem"], body["lines"] = "a2", [{"id": "v999999", "qty": 1}]
        self.assertEqual(self.client.post(url, json.dumps(body), content_type="application/json").status_code, 400)
        self.assertEqual(PosSale.objects.filter(register=self.register).count(), 1)
