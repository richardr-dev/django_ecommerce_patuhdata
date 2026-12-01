"""Stock that sold beyond the shelf shows as a real negative figure, and every invoice lowers the count on the stock card
and in Mutasi persediaan on its own date: "deficit" counts out, "deficit_release" counts back in, "deficit_cover" (a
receipt settling the minus) counts nothing, because the receipt already added its units.

Worked example: Kaos at stock 0, cost 50.000. Sell 10 → card -10. Receive 10 → card 0 (the cover adds nothing). Sell 4
more → -4; void that invoice → back to 0 with a "Stok minus dibatalkan" line."""
from decimal import Decimal

from django.urls import reverse
from test_sales_docs import Base

from apps.accounting.inventory_reports import mutation, stock_card
from apps.catalog.models import InventoryLevel, Product, Warehouse
from apps.orders.stock import receive_goods
from apps.tax.posting import void_invoice
from apps.tax.sales import create_sales_invoice


class MinusLedgerTests(Base):
    def setUp(self):
        super().setUp()
        self.store.allow_negative_stock = True
        self.store.save(update_fields=["allow_negative_stock"])
        self.kaos = Product.objects.create(store=self.store, sku="KS", name="Kaos", slug="kaos-m", price=100_000,
            cost_price=Decimal(50_000))
        self.warehouse = Warehouse.objects.filter(store=self.store).first()
        InventoryLevel.objects.create(warehouse=self.warehouse, product=self.kaos, on_hand=0)

    def sell(self, qty):
        return create_sales_invoice(self.store, lines=[{"product": self.kaos, "qty": qty, "unit_price": 100_000}],
            buyer_name="Budi", on_credit=True, actor=self.owner)

    def balances(self):
        return [(row["move"].kind, row["balance"]) for row in stock_card(self.store, self.kaos)["rows"]]

    def test_the_stock_card_counts_every_invoice(self):
        self.sell(10)
        self.assertEqual(self.balances(), [("deficit", -10)])
        receive_goods(store=self.store, product=self.kaos, quantity=10, unit_cost=Decimal(50_000),
            warehouse=self.warehouse)
        self.assertEqual(self.balances(), [("deficit", -10), ("receipt", 0)])
        invoice = self.sell(4)
        void_invoice(invoice, actor=self.owner)
        self.assertEqual(self.balances()[-2:], [("deficit", -4), ("deficit_release", 0)])
        self.assertEqual(stock_card(self.store, self.kaos)["closing"], 0)

    def test_mutation_counts_the_sale_on_its_date(self):
        self.sell(10)
        report = mutation(self.store, self.today, self.today)
        row = next(r for r in report["rows"] if r["product"] == self.kaos)
        self.assertEqual((row["sales"], row["closing"]), (-10, -10))

    def test_screens_show_the_minus_in_red(self):
        self.sell(10)
        self.client.force_login(self.owner)
        listing = self.client.get(reverse("merchant-entity-list", args=["products"]))
        self.assertContains(listing, '<span class="stock-minus">-10</span>', html=True)
        level = InventoryLevel.objects.get(product=self.kaos)
        self.assertEqual(level.available_shown, -10)
        self.assertContains(self.client.get(reverse("merchant-stock")), 'class="stock-minus">-10<')
        page = self.client.get(reverse("merchant-entity-edit", args=["products", self.kaos.pk]))
        self.assertContains(page, "Stok minus: -10")
        from apps.tax.invoice_form_views import _catalog
        self.assertEqual(next(e for e in _catalog(self.store) if e["sku"] == "KS")["stock"], -10)


class StockPageViewTests(Base):
    def test_kelola_stok_shows_the_figure_and_edits_only_on_request(self):
        from apps.catalog import variant_groups as vg
        self.store.allow_negative_stock = True
        self.store.save(update_fields=["allow_negative_stock"])
        shoe = Product.objects.create(store=self.store, sku="ZM", name="Zenko Max", slug="zenko-max-v", price=990_000,
            cost_price=Decimal(990_000))
        size = vg.create_group(shoe, name="BLACK", sku="ZM-BLK", sizes=["36"]).sizes.get()
        create_sales_invoice(self.store, lines=[{"variant": size, "qty": 10, "unit_price": 990_000}],
            buyer_name="Budi", on_credit=True, actor=self.owner)
        self.client.force_login(self.owner)
        page = self.client.get(reverse("merchant-stock") + "?q=zenko")
        self.assertContains(page, 'class="sv-count stock-minus"')
        self.assertContains(page, ">-10<")
        self.assertContains(page, "data-edit>Ubah stok</button>")
        self.assertContains(page, f'name="qty_{size.pk}" value="0" min="0" inputmode="numeric" aria-label="Stok fisik BLACK ukuran 36" disabled')


class ReceiptFormTests(Base):
    def test_picker_data_and_supplier_on_the_go(self):
        from apps.accounting.models import GoodsReceipt, Supplier
        from apps.accounting.views_receipts import _receipt_catalog
        entry = next(e for e in _receipt_catalog(self.store) if e["sku"] == "KBL")
        self.assertEqual((entry["name"], entry["cost"]), ("Kabel", "60000"))
        Supplier.objects.create(store=self.store, name="PT Lama")
        self.client.force_login(self.owner)
        page = self.client.get(reverse("merchant-goods-receipt-new"))
        self.assertContains(page, 'id="gr-catalog"')
        self.assertContains(page, '"name": "PT Lama"')
        url = reverse("merchant-goods-receipt-new")
        for name, idem in (("pt lama", "a1"), ("PT Baru Sekali", "a2")):
            self.client.post(url, {"idem": idem, "supplier_name": name, "supplier_id": "", "received_on": self.today.isoformat(),
                "sku[]": ["KBL"], "qty[]": ["2"], "unit_cost[]": ["60000"], "lot[]": [""], "expiry[]": [""]})
        self.assertEqual(Supplier.objects.filter(store=self.store, name__iexact="PT Lama").count(), 1)   # reused
        self.assertTrue(Supplier.objects.filter(store=self.store, name="PT Baru Sekali").exists())        # added
        self.assertEqual(GoodsReceipt.objects.filter(store=self.store).count(), 2)


class OpeningBalanceTests(Base):
    def test_a_history_below_zero_is_explained_in_one_go(self):
        from apps.orders.inventory import record_movement
        from apps.orders.stock import record_opening_balances, stock_audit
        level = InventoryLevel.objects.filter(product=self.kabel).first()
        record_opening_balances(self.store)                  # Base stocks the shelf without movements
        self.assertEqual(stock_audit(self.store), [])
        record_movement(store=self.store, kind="adjust", quantity=level.on_hand + 1, reason="t", inventory_level=level,
            previous_on_hand=level.on_hand + 1, new_on_hand=0, previous_reserved=0, new_reserved=0)
        self.assertEqual(len(stock_audit(self.store)), 1)    # the history now explains one unit less than the shelf
        record_opening_balances(self.store)
        self.assertEqual(stock_audit(self.store), [])
