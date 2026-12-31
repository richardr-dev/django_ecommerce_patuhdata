"""A finished marketplace order whose SKU was unknown, or whose shelf was short, is a sale without stock or HPP until
someone takes the stock (channels/late_stock.py, 2026-12-31).

Worked example: Kaos costs 40.000, sells at 100.000, 10 on the shelf. S1 sells 2 under the unknown code TT-KAOS.
  before   sales 200.000, HPP 0, shelf 10, Persediaan 400.000
  after    sales 200.000, HPP 80.000, shelf 8, Persediaan 320.000, all on the day of the sale"""
import datetime
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from apps.accounting import controls, inventory
from apps.accounting.ledger import account_balances, post_entry, post_everything
from apps.accounting.stock_adjustments import set_quantity
from apps.catalog.models import InventoryLevel, Product, ProductVariant, Warehouse
from apps.channels import late_stock
from apps.channels.mapping import resolve_unmapped
from apps.channels.models import ChannelOrder, SalesChannel, UnmappedSku
from apps.shops.models import Store
from apps.tax.models import CreditNote
from tests.test_marketplace_import_fixes import SHOPEE, _xlsx

D = Decimal


class LateStockTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user("late-stock")
        self.store = Store.objects.create(owner=self.owner, name="Toko", slug="toko-late")
        self.client.force_login(self.owner)
        self.gudang = Warehouse.objects.create(store=self.store, name="Gudang", code="G1")
        self.kaos = Product.objects.create(store=self.store, name="Kaos", slug="kaos", sku="KAOS", price=D(100_000),
            cost_price=D(40_000))
        self.level = InventoryLevel.objects.create(warehouse=self.gudang, product=self.kaos, on_hand=0)
        set_quantity(self.store, level=self.level, new_quantity=10, reason="opening")
        self.shopee = SalesChannel.objects.create(store=self.store, platform="shopee", name="Shopee")
        inventory.adjust_books(self.store, date=datetime.date(2026, 11, 1))

    def order(self, number, sku, qty=2, *, status="Selesai", returned=0, shop=None):
        shop = shop or self.shopee
        row = [number, status, "Kaos polos", sku, "", "100000", "100000", str(qty), str(returned), "0", "0", "0", "b", "B",
            "2026-11-20 10:00"]
        self.client.post(reverse("merchant-import"), {"platform": "shopee", "shop": shop.pk,
            "states": ["completed", "cancelled", "returned"], "file": _xlsx(SHOPEE, [row])})
        post_everything()
        return ChannelOrder.objects.get(external_order_id=number)

    def figures(self):
        books = {a.code: a.balance for a in account_balances(self.store)}
        self.level.refresh_from_db()
        return self.level.on_hand, books.get("5100", D(0)), books.get("1400", D(0)), books.get("4100", D(0))

    def match(self):
        resolve_unmapped(UnmappedSku.objects.get(sku="TT-KAOS", resolved=False), product=self.kaos)

    def press(self, action, *orders):
        return self.client.post(reverse("merchant-sku-map"), {"action": action, "order": [o.pk for o in orders]}, follow=True)

    def assert_books_agree(self):
        results = {c.key: c for c in controls.run_checks(self.store, datetime.date(2026, 12, 1))}
        for key in ("trial_balance", "inventory", "inventory_by_item", "stock_movements", "sale_cost_tie", "providers"):
            self.assertIn(results[key].status, ("ok", "info"), f"{key}: {results[key].summary}")

    def test_the_stock_and_cost_follow_once_the_sku_is_known(self):
        sale = self.order("S1", "TT-KAOS")
        self.assertEqual(self.figures(), (10, 0, D(400_000), D(200_000)))
        self.assertIn("belum dipetakan", late_stock.rows(self.store)[0].problem)
        self.press("take_stock", sale)                                # not yet: nobody knows what was sold
        self.assertEqual(self.figures()[0], 10)
        self.match()
        page = self.client.get(reverse("merchant-sku-map"))
        self.assertContains(page, "Siap dikurangi")
        self.press("take_stock", sale)
        self.assertEqual(self.figures(), (8, D(80_000), D(320_000), D(200_000)))
        self.press("take_stock", sale)                                # pressed twice: taken once
        self.assertEqual(self.figures()[0], 8)
        november = {a.code: a.balance for a in account_balances(self.store, end=datetime.date(2026, 11, 30))}
        self.assertEqual(november["5100"], D(80_000))                 # HPP in the month of the sale
        self.assertFalse(late_stock.waiting(self.store).exists())
        self.assert_books_agree()

    def test_a_return_after_that_brings_everything_back(self):
        sale = self.order("S1", "TT-KAOS")
        self.match()
        late_stock.take(sale)
        self.order("S1", "TT-KAOS", status="Pengembalian")
        self.assertEqual(self.figures(), (10, 0, D(400_000), 0))
        self.assert_books_agree()

    def test_a_partial_return_after_matching_is_credited(self):
        """The invoice line kept the temporary product, so the return found no line and was lost."""
        sale = self.order("S1", "TT-KAOS")
        self.match()
        late_stock.take(sale)
        self.order("S1", "TT-KAOS", returned=1)
        self.assertEqual(CreditNote.objects.get().total, D(100_000))
        self.assertEqual(self.figures()[:3], (9, D(40_000), D(360_000)))
        self.assert_books_agree()

    def test_a_short_shelf_waits_for_the_goods(self):
        sale = self.order("S1", "KAOS", 12)
        self.assertIn("kurang", self.press("take_stock", sale).content.decode())
        self.assertEqual(self.figures()[0], 10)
        from apps.orders.stock import receive_goods
        receive_goods(store=self.store, product=self.kaos, quantity=10, unit_cost=D(60_000))
        post_entry(self.store, date=datetime.date(2026, 11, 25), memo="Barang masuk", source=("journal", "masuk"),
            amounts={"1400": D(600_000), "3100": -D(600_000)})
        late_stock.take(sale)
        self.assertEqual(self.figures()[:2], (8, D(600_000)))         # 12 x the average of 40.000 and 60.000
        self.assertEqual(inventory.reconciliation(self.store)["difference"], 0)

    def test_counted_since_the_import_is_not_ticked_and_can_be_closed_without_touching_stock(self):
        sale = self.order("S1", "TT-KAOS")
        self.match()
        set_quantity(self.store, level=self.level, new_quantity=8, reason="correction")
        self.assertTrue(late_stock.rows(self.store)[0].recounted)
        before = self.figures()
        self.press("dismiss_stock", sale)
        self.assertEqual(self.figures(), before)
        self.assertFalse(late_stock.waiting(self.store).exists())

    def test_another_shop_with_the_same_code_sells_the_real_item(self):
        self.order("S1", "TT-KAOS")
        self.match()
        second = SalesChannel.objects.create(store=self.store, platform="shopee", name="Shopee dua")
        sale = self.order("S2", "tt-kaos", shop=second)
        self.assertEqual((sale.channel, sale.order.items.get().product, sale.attention), (second, self.kaos, ""))
        self.assertEqual(self.figures()[0], 8)

    def test_a_product_with_sizes_must_be_matched_to_its_size(self):
        self.order("S1", "TT-KAOS")
        ProductVariant.objects.create(product=self.kaos, name="M", sku="KAOS-M", price=D(100_000))
        self.match()
        self.assertIn("SKU ukurannya", late_stock.rows(self.store)[0].problem)

    def test_another_company_cannot_touch_it(self):
        sale = self.order("S1", "TT-KAOS")
        self.match()
        other = User.objects.create_user("late-other")
        Store.objects.create(owner=other, name="Lain", slug="toko-lain-late")
        self.client.force_login(other)
        self.press("take_stock", sale)
        self.assertEqual(self.figures()[0], 10)

    def test_the_page_suggests_the_only_catalog_sku_that_fits(self):
        ProductVariant.objects.create(product=self.kaos, name="Hitam / 41", sku="M2601-41-Black", price=D(100_000))
        self.order("S1", "M2601-41")
        page = self.client.get(reverse("merchant-sku-map"))
        self.assertEqual([row.suggested for row in page.context["queue"]], ["M2601-41-Black"])
