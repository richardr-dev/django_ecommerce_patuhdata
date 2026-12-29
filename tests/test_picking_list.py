"""Daftar ambil barang: one sheet with what to fetch from the shelf for every order waiting to be packed."""
import uuid

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from apps.catalog.models import (
    InventoryLevel,
    Product,
    ProductUnit,
    ProductVariant,
    VariantStock,
    Warehouse,
)
from apps.orders import picking
from apps.orders.inventory import commit_order_inventory, reserve_from_levels, reserve_variant
from apps.orders.models import InventoryMovement, Order, OrderItem, StockDeficit
from apps.shops.models import Store, StoreStaff
from apps.tax import sales_orders


class PickingTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user("pemilik")
        self.store = Store.objects.create(owner=self.owner, name="Maju Jaya", slug="maju")
        self.main = Warehouse.objects.create(store=self.store, name="Gudang Utama", code="U", priority=1)
        self.second = Warehouse.objects.create(store=self.store, name="Gudang Dua", code="D", priority=2)
        self.kabel = self.product("Kabel", "KBL")
        self.level = InventoryLevel.objects.create(warehouse=self.main, product=self.kabel, on_hand=40)
        ProductUnit.objects.create(product=self.kabel, name="dus", factor=12)
        self.shoe = self.product("Sepatu", "SPT")
        self.client.force_login(self.owner)
        self.url = reverse("merchant-order-picking")

    def product(self, name, sku, store=None):
        return Product.objects.create(store=store or self.store, name=name, slug=sku.lower(), sku=sku, price=1000,
            cost_price=500)

    def size(self, name, main=0, second=0):
        variant = ProductVariant.objects.create(product=self.shoe, name=name, sku=f"SPT-{name}", stock=main + second,
            cost_price=500)
        for warehouse, units in ((self.main, main), (self.second, second)):
            if units:
                VariantStock.objects.create(variant=variant, warehouse=warehouse, on_hand=units)
        return variant

    def order(self, *lines, status="paid", reserve=True, **fields):
        order = Order.objects.create(store=fields.pop("store", self.store), customer_name="Ibu Rahasia",
            phone="081200001111", shipping_address="x", subtotal=1, total=1, status=status,
            idempotency_key=uuid.uuid4().hex, **fields)
        for thing, quantity in lines:
            variant = thing if isinstance(thing, ProductVariant) else None
            product = variant.product if variant else thing
            item = OrderItem.objects.create(order=order, product=product, variant=variant, name=product.name,
                variant_name=variant.name if variant else "", sku=(variant or product).sku, unit_price=1,
                quantity=quantity, line_total=1)
            if reserve and variant:
                variant.refresh_from_db()
                reserve_variant(item, variant, quantity)
            elif reserve and product.inventory_levels.exists():
                reserve_from_levels(item, list(product.inventory_levels.order_by("warehouse__priority")), quantity)
        return order

    def sheets(self, pick):
        return {warehouse.name if warehouse else None: [(row.sku, row.quantity) for row in rows]
            for warehouse, rows in pick.sheets}

    def test_orders_are_added_up_per_product_with_the_orders_and_the_dus(self):
        first, second = self.order((self.kabel, 20)), self.order((self.kabel, 7), status="picking")
        self.order((self.kabel, 1), status="packed")            # already fetched
        self.order((self.kabel, 1), status="pending")           # not paid
        pick = picking.for_orders(self.store)
        self.assertEqual(self.sheets(pick), {"Gudang Utama": [("KBL", 27)]})
        row = pick.sheets[0][1][0]
        self.assertEqual(row.packs, "2 dus + 3 pcs")
        self.assertEqual(row.orders, {picking.order_label(first): 20, picking.order_label(second): 7})
        self.assertEqual((pick.order_count, pick.units, pick.short), (2, 27, []))

    def test_a_product_in_two_warehouses_is_fetched_where_it_was_set_aside(self):
        InventoryLevel.objects.create(warehouse=self.second, product=self.kabel, on_hand=10)
        self.order((self.kabel, 45))
        self.assertEqual(self.sheets(picking.for_orders(self.store)),
            {"Gudang Utama": [("KBL", 40)], "Gudang Dua": [("KBL", 5)]})

    def test_two_orders_of_one_size_are_not_sent_to_the_same_box(self):
        size = self.size("41", main=3, second=5)
        self.order((size, 2))
        self.order((size, 4))
        expected = {"Gudang Utama": [("SPT-41", 3)], "Gudang Dua": [("SPT-41", 3)]}
        self.assertEqual(self.sheets(picking.for_orders(self.store)), expected)

    def test_the_sheet_names_the_warehouse_the_books_took_a_size_from(self):
        size = self.size("41", main=3, second=5)
        order = self.order((size, 4))
        before = self.sheets(picking.for_orders(self.store))
        commit_order_inventory(order)
        after = self.sheets(picking.for_orders(self.store))
        self.assertEqual(before, {"Gudang Utama": [("SPT-41", 3)], "Gudang Dua": [("SPT-41", 1)]})
        self.assertEqual(after, before)

    def test_sizes_stand_in_counting_order(self):
        sizes = [self.size(name, main=5) for name in ("10", "9", "100")]
        self.order(*[(size, 1) for size in sizes])
        self.assertEqual([sku for sku, _n in self.sheets(picking.for_orders(self.store))["Gudang Utama"]],
            ["SPT-9", "SPT-10", "SPT-100"])

    def test_units_sold_beyond_the_shelf_are_listed_apart(self):
        self.level.on_hand = 6
        self.level.save()
        order = self.order((self.kabel, 10))                    # 6 set aside, 4 short
        StockDeficit.objects.create(store=self.store, product=self.kabel, order_item=order.items.get(),
            inventory_level=self.level, warehouse=self.main, quantity=4, provisional_cost=500)
        pick = picking.for_orders(self.store)
        self.assertEqual(self.sheets(pick), {"Gudang Utama": [("KBL", 6)]})
        self.assertEqual([(row.sku, row.quantity) for row in pick.short], [("KBL", 4)])
        self.assertContains(self.client.get(self.url), "BELUM BISA DIAMBIL")

    def test_goods_without_a_stock_record_are_still_on_the_list(self):
        self.order((self.product("Kartu ucapan", "KRT"), 2))
        self.assertEqual(self.sheets(picking.for_orders(self.store)), {None: [("KRT", 2)]})
        self.assertContains(self.client.get(self.url), "Barang yang stoknya tidak dihitung")

    def test_marketplace_orders_are_added_only_when_asked(self):
        self.order((self.kabel, 1))
        self.order((self.kabel, 5), channel="shopee", external_order_id="SHP123")
        self.assertEqual(picking.for_orders(self.store).units, 1)
        self.assertContains(self.client.get(self.url), "Termasuk marketplace (2)")
        page = self.client.get(self.url, {"marketplace": "1"})
        self.assertEqual(page.context["pick"].units, 6)
        self.assertContains(page, "SHP123")

    def test_ticked_orders_only_and_the_packed_one_is_named(self):
        ticked, packed = self.order((self.kabel, 2)), self.order((self.kabel, 3), status="packed")
        self.order((self.kabel, 9))
        page = self.client.get(self.url, {"id": [str(ticked.pk), str(packed.pk)], "print": "1"})
        self.assertEqual(page.context["pick"].units, 2)
        self.assertContains(page, "1 pesanan yang dicentang tidak ikut")

    def test_opening_the_sheet_moves_nothing_and_shows_no_buyer(self):
        order = self.order((self.kabel, 2))
        moves = InventoryMovement.objects.count()
        page = self.client.get(self.url)
        self.assertNotContains(page, "Ibu Rahasia")
        self.assertNotContains(page, "0812")
        order.refresh_from_db()
        self.level.refresh_from_db()
        self.assertEqual((order.status, self.level.on_hand, InventoryMovement.objects.count()), ("paid", 40, moves))

    def test_another_company_and_the_wrong_role_see_nothing(self):
        other = Store.objects.create(owner=User.objects.create_user("lain"), name="Lain", slug="lain")
        foreign = self.order((self.product("Rahasia", "RHS", other), 3), store=other)
        page = self.client.get(self.url, {"id": str(foreign.pk)})
        self.assertNotContains(page, "RHS")
        self.assertEqual(self.client.get(self.url, {"id": "bukan-id"}).status_code, 404)
        for role, status in (("warehouse", 200), ("viewer", 404), ("finance", 404)):
            person = User.objects.create_user(f"staf-{role}")
            StoreStaff.objects.create(store=self.store, user=person, role=role)
            self.client.force_login(person)
            self.assertEqual(self.client.get(self.url).status_code, status, role)

    def test_a_sales_order_lists_what_is_still_to_be_delivered(self):
        so = sales_orders.create_sales_order(self.store, lines=[{"product": self.kabel, "qty": 50,
            "unit_price": 1000}], buyer_name="Toko Ani", actor=self.owner)
        sales_orders.create_delivery(so, quantities={so.lines.get().pk: 10}, actor=self.owner)
        pick = picking.for_sales_orders(self.store)
        self.assertEqual(self.sheets(pick), {"Gudang Utama": [("KBL", 30)]})     # 40 held, 10 delivered
        self.assertEqual([(row.sku, row.quantity) for row in pick.short], [("KBL", 10)])
        self.assertContains(self.client.get(self.url, {"so": str(so.pk)}), so.number)
        self.assertContains(self.client.get(self.url, {"so": "semua"}), so.number)
        self.assertContains(self.client.get(reverse("merchant-sales-order-detail", args=[so.pk])), f"{self.url}?so={so.pk}")
        self.assertContains(self.client.get(reverse("merchant-sales-orders")), f"{self.url}?so=semua")

    def test_pesanan_offers_the_sheet_for_the_queue_and_for_ticked_orders(self):
        self.order((self.kabel, 1))
        page = self.client.get(reverse("merchant-orders"), {"tab": "pack"})
        self.assertContains(page, "Daftar ambil barang")
        self.assertContains(page, f'formaction="{self.url}"')

    def test_an_empty_queue_says_so(self):
        self.assertContains(self.client.get(self.url), "Belum ada pesanan yang menunggu dikemas.")
