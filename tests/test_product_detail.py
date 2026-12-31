"""Halaman produk (``catalog/product_detail.py``): the read-only product page: stock per warna and ukuran, sales per
channel with a mitra's kept apart, who may open it, and links to it from the list and the search."""
from datetime import date
from decimal import Decimal

from django.contrib.auth.models import User
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from apps.catalog.models import InventoryLevel, Product, ProductVariant, Warehouse
from apps.orders.models import InventoryMovement, Order, OrderItem, StockDeficit
from apps.settlements.models import ConsignmentPartner
from apps.shops.models import Store, StoreStaff
from apps.tax.models import Invoice

D = Decimal


class ProductDetailTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user("pv-owner")
        self.store = Store.objects.create(owner=self.owner, name="Ruuma", slug="ruuma-pv")
        self.client.force_login(self.owner)
        self.gudang = Warehouse.objects.create(store=self.store, name="Gudang", code="G1")
        self.toko = Warehouse.objects.create(store=self.store, name="Toko", code="T1", is_outlet=True)
        self.shoe = Product.objects.create(store=self.store, name="Kets Lari", slug="kets", sku="KTS",
            price=D(300_000), cost_price=D(150_000), brand="Ruuma")
        self.sizes = {}
        for colour, size, stock in (("Hitam", "42", 0), ("Hitam", "41", 5), ("Putih", "41", 1203)):
            self.sizes[colour, size] = ProductVariant.objects.create(product=self.shoe, name=f"{colour} / {size}",
                sku=f"KTS-{colour[:3].upper()}-{size}", stock=stock, attributes={"Varian": colour, "Ukuran": size})

    def url(self, product=None):
        return reverse("merchant-product-detail", args=[(product or self.shoe).pk])

    def sell(self, variant, units, *, channel="shopee", source="", partner=None, status="paid"):
        order = Order.objects.create(store=self.store, channel=channel, ab_shop_source=source,
            consignment_partner=partner, status=status, customer_name="A", subtotal=0, total=0,
            idempotency_key=f"pv-{Order.objects.count()}")
        OrderItem.objects.create(order=order, product=self.shoe, variant=variant, name="x", sku=variant.sku,
            unit_price=D(300_000), quantity=units, line_total=D(300_000) * units)
        return order

    def test_stock_per_colour_and_size(self):
        r = self.client.get(self.url())
        self.assertEqual(r.status_code, 200)
        matrix = r.context["d"]["matrix"]
        self.assertEqual(matrix["sizes"], ["41", "42"])
        self.assertEqual([(m["name"], m["cells"], m["total"]) for m in matrix["rows"]],
            [("Hitam", [5, 0], 5), ("Putih", [1203, None], 1203)])
        self.assertEqual((matrix["totals"], matrix["total"]), ([1208, 0], r.context["row"]["stock"]))
        self.assertContains(r, "1.203")
        self.assertContains(r, "KTS-HIT-41")
        self.assertContains(r, "Ubah produk")

    def test_stock_minus_is_the_lists_figure(self):
        line = self.sell(self.sizes["Hitam", "42"], 2).items.get()
        StockDeficit.objects.create(order_item=line, store=self.store, product=self.shoe, variant=self.sizes["Hitam", "42"], quantity=2,
            provisional_cost=D(150_000))
        r = self.client.get(self.url())
        self.assertEqual(r.context["d"]["matrix"]["rows"][0]["cells"], [5, -2])
        listed = self.client.get(reverse("merchant-entity-list", args=["products"])).context["products"][0]
        self.assertEqual(r.context["row"]["stock"], listed["stock"])

    def test_sales_per_channel_keep_a_mitras_shopee_apart(self):
        partner = ConsignmentPartner.objects.create(store=self.store, name="ABShop")
        black = self.sizes["Hitam", "41"]
        self.sell(black, 3)
        self.sell(black, 5, channel="abshop", source="shopee", partner=partner, status="pending")
        self.sell(black, 9, status="cancelled")
        void = self.sell(black, 7)
        Invoice.objects.create(store=self.store, order=void, number="V1", issued_on=date.today(), status="void",
            subtotal=0, total=0, tax_base=0)
        r = self.client.get(self.url())
        d = r.context["d"]
        self.assertEqual([(c["label"], c["mitra"], c["units"], c["bar"]) for c in d["channels"]],
            [("Shopee", "ABShop", 5, 100.0), ("Shopee", "", 3, 60.0)])
        listed = self.client.get(reverse("merchant-entity-list", args=["products"])).context["products"][0]
        self.assertEqual((d["sold"], d["omzet"]), (listed["product"].sold, D(2_400_000)))
        self.assertContains(r, "width:60.0%")

    def test_product_without_sizes_and_with_its_movements(self):
        mug = Product.objects.create(store=self.store, name="Mug", slug="mug", sku="MUG", price=D(20_000))
        level = InventoryLevel.objects.create(product=mug, warehouse=self.gudang, on_hand=4)
        InventoryMovement.objects.create(store=self.store, inventory_level=level, kind="receipt", quantity=4,
            previous_on_hand=0, new_on_hand=4, previous_reserved=0, new_reserved=0)
        r = self.client.get(self.url(mug))
        self.assertIsNone(r.context["d"]["matrix"])
        self.assertEqual([(m["sku"], m["in"]) for m in r.context["d"]["moves"]], [("MUG", 4)])
        self.assertContains(r, "Belum diisi")
        self.assertNotContains(r, "Daftar SKU")

    def test_who_may_open_it(self):
        other = Store.objects.create(owner=User.objects.create_user("pv-other"), name="Lain", slug="lain-pv")
        theirs = Product.objects.create(store=other, name="Milik lain", slug="lain", sku="L", price=D(1))
        self.assertEqual(self.client.get(self.url(theirs)).status_code, 404)
        for role, status, edit in (("warehouse", 200, False), ("viewer", 200, False), ("ops", 200, True)):
            user = User.objects.create_user(f"pv-{role}")
            StoreStaff.objects.create(store=self.store, user=user, role=role)
            self.client.force_login(user)
            r = self.client.get(self.url())
            self.assertEqual(r.status_code, status, role)
            self.assertEqual("Ubah produk" in r.content.decode(), edit, role)

    def test_staff_of_one_site_see_that_site_only(self):
        user = User.objects.create_user("pv-site")
        member = StoreStaff.objects.create(store=self.store, user=user, role="warehouse")
        member.sites.add(self.toko)
        mug = Product.objects.create(store=self.store, name="Mug", slug="mug", sku="MUG", price=D(20_000))
        for place, units in ((self.gudang, 4), (self.toko, 6)):
            level = InventoryLevel.objects.create(product=mug, warehouse=place, on_hand=units)
            InventoryMovement.objects.create(store=self.store, inventory_level=level, kind="receipt", quantity=units,
                previous_on_hand=0, new_on_hand=units,
                previous_reserved=0, new_reserved=0)
        self.client.force_login(user)
        r = self.client.get(self.url(mug))
        self.assertEqual(r.status_code, 200)
        self.assertEqual([m["in"] for m in r.context["d"]["moves"]], [6])
        self.assertNotContains(r, "Terjual di mana")

    def test_list_and_search_open_the_page(self):
        self.assertContains(self.client.get(reverse("merchant-entity-list", args=["products"])),
            f'class="pl-name" href="{self.url()}"')
        from apps.orders.search import search
        self.assertIn(self.url(), str(search(self.store, "Kets")))

    def test_queries_do_not_grow_with_the_sizes(self):
        self.client.get(self.url())
        with CaptureQueriesContext(connection) as few:
            self.client.get(self.url())
        for n in range(20):
            ProductVariant.objects.create(product=self.shoe, name=f"Biru / {n}", sku=f"KTS-B-{n}", stock=1,
                attributes={"Varian": "Biru", "Ukuran": str(n)})
        with CaptureQueriesContext(connection) as many:
            self.client.get(self.url())
        self.assertLessEqual(len(many), len(few))
