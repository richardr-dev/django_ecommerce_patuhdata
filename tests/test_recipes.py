"""Resep: a dish sold takes its ingredients at their cost, the sale itself stays an ordinary sale, and undoing it
brings the ingredients back. The books and the shelf agree after every step."""
from decimal import Decimal as D

from django.urls import reverse
from test_pos import PosBase, balance

from apps.accounting import inventory_rounding
from apps.accounting.cash_purchase import buy_for_cash
from apps.accounting.inventory import goods_in_transit
from apps.accounting.ledger import COGS, INVENTORY
from apps.accounting.models import Bill, Supplier
from apps.accounting.payables import PayableError, create_bill, receive_bill
from apps.accounting.supplier_notes import create_debit_note
from apps.catalog import units
from apps.catalog.models import InventoryLevel, Product, ProductVariant
from apps.kitchen import services as kitchen
from apps.kitchen.models import Cooking, Recipe
from apps.orders import start_guide
from apps.orders.stock import receive_goods, stock_audit, stock_in
from apps.pos import services as pos
from apps.shops.models import AuditLog
from apps.tax import sales_orders
from apps.tax.posting import void_invoice
from apps.tax.sales import StockShortage, create_sales_invoice, update_sales_invoice


class KitchenBase(PosBase):
    """Nasi goreng Rp25.000 = 150 g beras (Rp14/g) + 1 telur (Rp2.000) = Rp4.100."""

    def setUp(self):
        super().setUp()
        self.beras = self.item("BRS", "Beras", 0, "gram")
        self.telur = self.item("TLR", "Telur", 0, "butir")
        self.nasgor = self.item("NSG", "Nasi goreng", 25_000, "porsi")
        self.buy(self.beras, 10_000, 14)
        self.buy(self.telur, 30, 2_000)
        self.recipe = kitchen.save_recipe(self.store, product=self.nasgor, lines=[(self.beras, None, 150),
            (self.telur, None, 1)], actor=self.owner)

    def item(self, sku, name, price, base):
        return Product.objects.create(store=self.store, sku=sku, name=name, slug=sku.lower(), price=price, base_unit=base)

    def buy(self, product, quantity, cost, warehouse=None):
        receive_goods(store=self.store, product=product, quantity=quantity, unit_cost=D(cost), warehouse=warehouse or self.outlet)

    def held(self, product):
        return sum(InventoryLevel.objects.filter(product=product).values_list("on_hand", flat=True))

    def unexplained(self):
        """Food whose stock its movements do not explain (Kabel and Lampu start without an opening movement)."""
        return [(str(item), had, moved) for item, had, moved in stock_audit(self.store)
            if item.product_id not in (self.kabel.pk, self.lampu.pk)]

    def serve(self, qty=1, **kwargs):
        return create_sales_invoice(self.store, lines=[{"product": self.nasgor, "qty": qty, "unit_price": D(25_000)}],
            buyer_name="Budi", on_credit=True, actor=kwargs.pop("actor", self.owner), **kwargs)

    def shelf_value(self):
        return sum(level.on_hand * (level.product.cost_price or 0) for level in InventoryLevel.objects.filter(
            warehouse__store=self.store).select_related("product"))


class SellingTests(KitchenBase):
    def test_a_receipt_at_the_kasir_takes_the_ingredients_and_books_their_cost(self):
        self.open()
        before, books = self.shelf_value(), balance(self.store, INVENTORY)
        sale = self.sell(lines=[{"product": self.nasgor, "qty": 2}], tenders=[{"method": "cash", "amount": 60_000}])
        self.assertEqual((self.held(self.beras), self.held(self.telur), self.held(self.nasgor)), (9_700, 28, 0))
        self.assertEqual(balance(self.store, COGS), D(8_200))
        self.assertEqual(sale.invoice.order.items.get().unit_cost, D(4_100))
        self.assertEqual(before - self.shelf_value(), D(8_200))                       # the shelf fell by what the books say
        self.assertEqual(books - balance(self.store, INVENTORY), D(8_200))
        self.assertEqual(self.unexplained(), [])
        cooking = Cooking.objects.get()
        self.assertEqual((cooking.order_id, cooking.quantity, cooking.unit_cost), (sale.invoice.order_id, 2, D(4_100)))

    def test_voiding_the_receipt_brings_the_ingredients_back(self):
        self.open()
        sale = self.sell(lines=[{"product": self.nasgor, "qty": 2}], tenders=[{"method": "cash", "amount": 60_000}])
        pos.void_sale(sale, actor=self.kasir, reason="salah ketik")
        self.assertEqual((self.held(self.beras), self.held(self.telur), self.held(self.nasgor)), (10_000, 30, 0))
        self.assertEqual(balance(self.store, COGS), D(0))
        self.assertEqual(Cooking.objects.get().status, Cooking.VOID)
        self.beras.refresh_from_db()
        self.assertEqual(self.beras.cost_price, D(14))
        self.assertEqual(self.unexplained(), [])

    def test_the_kasir_shows_how_many_portions_are_left_and_hides_bare_ingredients(self):
        items = {item["sku"]: item for item in pos.catalog(self.store, self.outlet)}
        self.assertEqual(items["NSG"]["stock"], 30)                                    # 30 eggs, rice for 66
        self.assertNotIn("BRS", items)
        self.assertEqual(items["KBL"]["stock"], 20)                                    # other goods as before
        self.assertEqual({i["sku"]: i["stock"] for i in pos.catalog(self.store, self.gudang)}["NSG"], 0)

    def test_short_of_an_ingredient_is_refused_by_name_and_nothing_moves(self):
        with self.assertRaisesMessage(StockShortage, "Telur butuh 31, tersedia 30"):
            self.serve(31)
        self.assertEqual((self.held(self.beras), self.held(self.telur), Cooking.objects.count()), (10_000, 30, 0))

    def test_a_company_with_stok_minus_sells_short_and_the_next_cooking_catches_up(self):
        self.serve(1)
        self.store.allow_negative_stock = True
        self.store.save(update_fields=["allow_negative_stock"])
        self.serve(40)                                                                 # only 29 eggs left
        self.assertEqual(self.held(self.telur), 29)
        self.buy(self.telur, 60, 2_000)
        self.serve(1)
        self.assertEqual(self.held(self.telur), 29 + 60 - 41)                          # 40 open and this one
        self.assertEqual(self.held(self.beras), 10_000 - 150 * 42)
        self.assertEqual(self.unexplained(), [])

    def test_a_dish_never_cooked_before_sells_short_at_its_recipe_cost(self):
        self.store.allow_negative_stock = True
        self.store.save(update_fields=["allow_negative_stock"])
        self.serve(31)                                                                 # 30 eggs
        self.assertEqual((balance(self.store, COGS), self.held(self.telur)), (D(4_100 * 31), 30))
        self.buy(self.telur, 10, 3_000)                                                # dearer eggs: average Rp2.250
        self.serve(1)
        self.assertEqual((self.held(self.telur), self.held(self.nasgor)), (8, 0))
        self.assertEqual(balance(self.store, COGS), D(32) * (150 * 14 + 2_250))        # corrected for the first 31 too

    def test_editing_the_invoice_cooks_only_what_it_now_says(self):
        invoice = self.serve(5)
        update_sales_invoice(invoice, buyer_name="Budi", issued_on=self.today, due_date=None, notes="",
            lines=[{"product": self.nasgor, "qty": 2, "unit_price": D(25_000)}], actor=self.owner)
        self.assertEqual((self.held(self.beras), self.held(self.telur)), (9_700, 28))
        self.assertEqual(balance(self.store, COGS), D(8_200))
        void_invoice(invoice, actor=self.owner)
        self.assertEqual((self.held(self.beras), self.held(self.telur)), (10_000, 30))

    def test_a_finished_dish_on_the_shelf_is_sold_before_cooking_more(self):
        kitchen.cook(self.recipe, 3, warehouse=self.outlet, actor=self.owner)
        self.serve(4)
        self.assertEqual((self.held(self.telur), self.held(self.nasgor)), (26, 0))

    def test_goods_without_a_recipe_sell_as_before(self):
        self.invoice(kabel=2)
        self.assertEqual(Cooking.objects.count(), 0)


class RecipeRuleTests(KitchenBase):
    def test_an_ingredient_cooked_in_a_batch(self):
        cabai, sambal = self.item("CBI", "Cabai", 0, "gram"), self.item("SBL", "Sambal", 0, "gram")
        self.buy(cabai, 3_000, 50)
        batch = kitchen.save_recipe(self.store, product=sambal, portions=2_000, on_sale=False, lines=[(cabai, None, 1_000)])
        kitchen.save_recipe(self.store, product=self.nasgor, lines=[(self.telur, None, 1), (sambal, None, 20)])
        with self.assertRaisesMessage(StockShortage, "Sambal butuh 20, tersedia 0"):   # never cooked by itself
            self.serve(1)
        value = self.shelf_value()
        kitchen.cook(batch, 2_000, warehouse=self.outlet, actor=self.owner)
        self.assertEqual(self.shelf_value(), value)                                    # cooking changes no value
        self.serve(1)
        self.assertEqual((self.held(sambal), balance(self.store, COGS)), (1_980, D(2_500)))   # egg 2.000 + 20 g at Rp25

    def test_an_ingredient_that_is_itself_cooked_on_sale(self):
        teh, gula, manis = self.item("TEH", "Teh", 0, "gram"), self.item("GLA", "Gula", 0, "gram"), self.item("SRP", "Sirup", 0, "ml")
        es = self.item("EST", "Es teh", 5_000, "gelas")
        self.buy(teh, 100, 100)
        self.buy(gula, 1_000, 15)
        kitchen.save_recipe(self.store, product=manis, lines=[(gula, None, 1)])
        kitchen.save_recipe(self.store, product=es, lines=[(teh, None, 5), (manis, None, 20)])
        invoice = create_sales_invoice(self.store, lines=[{"product": es, "qty": 1, "unit_price": D(5_000)}],
            buyer_name="Ani", on_credit=True, actor=self.owner)
        self.assertEqual((self.held(gula), self.held(manis), balance(self.store, COGS)), (980, 0, D(800)))
        void_invoice(invoice, actor=self.owner)
        self.assertEqual((self.held(gula), self.held(teh), self.held(manis)), (1_000, 100, 0))
        with self.assertRaisesMessage(kitchen.RecipeError, "sendiri dibuat dari"):     # sugar from iced tea
            kitchen.save_recipe(self.store, product=gula, lines=[(es, None, 1)])

    def test_each_size_has_its_own_recipe(self):
        kopi, susu = self.item("KPI", "Kopi susu", 18_000, "gelas"), self.item("SSU", "Susu", 0, "ml")
        self.buy(susu, 1_000, 20)
        big = ProductVariant.objects.create(product=kopi, name="Besar", sku="KPI-L", price=D(22_000))
        with self.assertRaisesMessage(kitchen.RecipeError, "setiap ukurannya"):
            kitchen.save_recipe(self.store, product=kopi, lines=[(susu, None, 100)])
        kitchen.save_recipe(self.store, product=kopi, variant=big, lines=[(susu, None, 200)])
        self.open()
        self.assertEqual({i["sku"]: i["stock"] for i in pos.catalog(self.store, self.outlet)}["KPI-L"], 5)
        sale = self.sell(lines=[{"product": kopi, "variant": big, "qty": 2}], tenders=[{"method": "cash", "amount": 50_000}])
        big.refresh_from_db()
        self.assertEqual((self.held(susu), big.stock, balance(self.store, COGS)), (600, 0, D(8_000)))
        pos.void_sale(sale, actor=self.kasir)
        self.assertEqual(self.held(susu), 1_000)
        self.assertEqual(self.unexplained(), [])

    def test_no_cost_is_never_guessed(self):
        garam = self.item("GRM", "Garam", 0, "gram")
        stock_in(store=self.store, product=garam, quantity=100, kind="receipt", reason="tes", warehouse=self.outlet)
        kitchen.save_recipe(self.store, product=self.nasgor, lines=[(garam, None, 5)])
        with self.assertRaisesMessage(StockShortage, "Garam belum punya harga pokok"):
            self.serve(1)

    def test_another_companys_goods_are_refused(self):
        from apps.shops.models import Store
        other = Store.objects.create(owner=self.owner, name="Lain", slug="lain")
        foreign = Product.objects.create(store=other, sku="X", name="X", slug="x", price=1)
        with self.assertRaises(kitchen.RecipeError):
            kitchen.save_recipe(self.store, product=self.nasgor, lines=[(foreign, None, 1)])


class PageTests(KitchenBase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.owner)

    def test_the_menu_shows_cost_and_margin(self):
        page = self.client.get(reverse("merchant-recipes"))
        for text in ("Nasi goreng", "Rp4.100", "16,4%", "Rp20.900"):
            self.assertContains(page, text)

    def test_a_recipe_is_written_and_changed_on_the_page(self):
        self.recipe.delete()
        url = reverse("merchant-recipe-new")
        self.assertContains(self.client.get(url), "Kapan dimasak?")
        self.client.post(url, {"menu": "NSG", "when": "sale", "sku[]": ["BRS", "TLR"], "qty[]": ["200", "2"]})
        recipe = Recipe.objects.get(product=self.nasgor)
        self.assertEqual([(line.sku, line.quantity) for line in recipe.lines.all()], [("BRS", 200), ("TLR", 2)])
        edit = reverse("merchant-recipe", args=[recipe.pk])
        self.assertContains(self.client.get(edit), "Resep Nasi goreng")
        self.assertContains(self.client.post(edit, {"when": "sale", "sku[]": ["TIDAK-ADA"], "qty[]": ["1"]}), "tidak ditemukan")
        self.client.post(edit, {"action": "toggle"})
        recipe.refresh_from_db()
        self.assertFalse(recipe.is_active)

    def test_a_new_dish_is_made_with_its_recipe_or_not_at_all(self):
        url = reverse("merchant-recipe-new")
        form = {"dish": "new", "dish_name": "Telur ceplok", "dish_sku": "TCP", "dish_price": "8.000", "dish_base": "porsi",
            "when": "sale", "sku[]": ["Telur · TLR"], "qty[]": ["1"]}
        self.assertContains(self.client.post(url, {**form, "qty[]": ["0"]}), "Telur ceplok")      # refused, still typed
        self.assertFalse(Product.objects.filter(sku="TCP").exists())
        self.client.post(url, form)
        recipe = Recipe.objects.get(product__sku="TCP")
        self.assertEqual((recipe.product.price, recipe.product.base_unit, recipe.lines.get().sku), (8_000, "porsi", "TLR"))
        self.assertContains(self.client.post(url, {**form, "dish_sku": "TC2", "sku[]": ["tidak ada"]}), "tidak ada tidak ditemukan")

    def test_an_ingredient_added_from_the_recipe_form_comes_back_as_json(self):
        url, ask = reverse("merchant-ingredients"), {"HTTP_ACCEPT": "application/json"}
        form = {"name": "Garam", "sku": "GRM", "base": "gram"}
        self.assertEqual(self.client.post(url, form, **ask).json()["item"]["label"], "Garam · GRM")
        self.assertIn("sudah dipakai", self.client.post(url, form, **ask).json()["error"])

    def test_the_ingredient_list_shows_stock_price_and_dishes(self):
        units.save_unit(self.beras, name="sak", factor=25_000)
        kitchen.add_ingredient(self.store, name="Garam", sku="GRM", base="gram")
        page = self.client.get(reverse("merchant-ingredients"))
        for text in ("10.000 gram", "0,4 sak", "Rp14 per gram", "Rp350.000 per sak", "Nasi goreng", "Belum pernah dibeli"):
            self.assertContains(page, text)
        self.assertNotContains(page, "bahan habis")                                           # salt is in no recipe yet
        self.assertNotContains(page, "<b>Nasi goreng</b>")                                    # the dish is no ingredient

    def test_a_batch_is_cooked_once_per_form_and_can_be_cancelled(self):
        url, data = reverse("merchant-cooking"), {"recipe": self.recipe.pk, "quantity": "4", "warehouse": self.outlet.pk, "idem": "a"}
        self.client.post(url, data)
        self.assertContains(self.client.post(url, data, follow=True), "sudah dicatat")
        cooking = Cooking.objects.get()
        self.assertEqual((self.held(self.nasgor), self.held(self.telur)), (4, 26))
        self.client.post(url, {"action": "void", "cooking": cooking.pk})
        self.assertEqual((self.held(self.nasgor), self.held(self.telur)), (0, 30))
        self.assertTrue(AuditLog.objects.filter(action="cooking.voided").exists())

    def test_usage_compares_the_recipes_with_the_count(self):
        from apps.accounting.stock_adjustments import post_adjustment
        from apps.orders.stock import stock_out
        self.serve(10, warehouse=self.outlet)
        post_adjustment(self.store, warehouse=self.outlet, adjusted_on=self.today, reason="damaged",
            lines=[{"product": self.telur, "quantity": -2}], actor=self.owner)
        stock_out(store=self.store, product=self.beras, quantity=75, kind="opname", reason="hitung", unit_cost=D(14), warehouse=self.outlet)
        rows = {row["sku"]: row for row in kitchen.usage(self.store, self.today, self.today)}
        self.assertEqual((rows["TLR"]["used"], rows["TLR"]["waste"], rows["TLR"]["left"]), (10, 2, 18))
        self.assertEqual((rows["BRS"]["used"], rows["BRS"]["count"], rows["BRS"]["count_value"], rows["BRS"]["share"]),
            (1_500, -75, D(-1_050), D("-5.0")))
        self.assertContains(self.client.get(reverse("merchant-ingredient-usage")), "−Rp1.050")

    def test_the_menu_link_shows_only_for_a_company_that_cooks(self):
        self.assertContains(self.client.get(reverse("merchant-cooking")), "Resep &amp; bahan")
        start_guide.set_ways(self.store, self.owner, ["toko"])
        self.assertIn("kuliner", self.store.selling_ways)            # a company with recipes keeps its menu link
        Recipe.objects.all().delete()
        start_guide.set_ways(self.store, self.owner, ["toko"])
        link = f'href="{reverse("merchant-recipes")}"'
        self.assertNotContains(self.client.get(reverse("merchant-stock")), link)
        self.store.selling_ways = ["kuliner"]
        self.store.save(update_fields=["selling_ways"])
        self.assertContains(self.client.get(reverse("merchant-stock")), link)

    def test_the_mutation_report_has_a_cooking_column(self):
        from apps.accounting.inventory_reports import mutation
        self.serve(1)
        rows = {row["sku"]: row for row in mutation(self.store, self.today, self.today)["rows"]}
        self.assertEqual((rows["BRS"]["cooking"], rows["NSG"]["cooking"], rows["NSG"]["sales"]), (-150, 1, -1))


class CateringTests(KitchenBase):
    """A catering order: delivered with a surat jalan, invoiced afterwards."""

    def setUp(self):
        super().setUp()
        self.client.force_login(self.owner)

    def order(self, qty=10):
        return sales_orders.create_sales_order(self.store, lines=[{"product": self.nasgor, "qty": qty,
            "unit_price": D(25_000)}], buyer_name="PT Rapat", actor=self.owner)

    def send(self, order, qty):
        return sales_orders.create_delivery(order, quantities={order.lines.get().pk: qty}, actor=self.owner,
            warehouse=self.outlet)

    def test_a_delivery_cooks_and_its_invoice_does_not_cook_again(self):
        before, order = self.shelf_value(), self.order()
        delivery = self.send(order, 10)
        self.assertEqual((self.held(self.beras), self.held(self.telur), self.held(self.nasgor)), (8_500, 20, 0))
        self.assertEqual((delivery.value, before - self.shelf_value()), (D(41_000), D(41_000)))
        sales_orders.invoice_deliveries(order, [delivery], actor=self.owner)
        self.assertEqual(balance(self.store, COGS), D(41_000))
        self.assertEqual((Cooking.objects.count(), self.held(self.telur)), (1, 20))
        self.assertContains(self.client.get(reverse("merchant-cooking")), delivery.number)
        self.assertEqual(self.unexplained(), [])

    def test_a_cancelled_delivery_brings_the_ingredients_back(self):
        delivery = self.send(self.order(), 10)
        sales_orders.cancel_delivery(delivery, actor=self.owner)
        self.assertEqual((self.held(self.beras), self.held(self.telur), self.held(self.nasgor)), (10_000, 30, 0))
        self.assertEqual(Cooking.objects.get().status, "void")
        self.assertEqual(self.unexplained(), [])

    def test_a_delivery_short_of_an_ingredient_is_refused_whole(self):
        with self.assertRaisesMessage(sales_orders.SalesOrderError, "Telur butuh 40, tersedia 30"):
            self.send(self.order(40), 40)
        self.assertEqual((self.held(self.beras), Cooking.objects.count()), (10_000, 0))

    def test_a_refunded_dish_is_not_put_back_on_the_shelf_by_default(self):
        self.open()
        sale = pos.sell(self.register, cashier=self.owner, lines=[{"product": self.nasgor, "qty": 1, "unit_price": 25_000},
            {"product": self.kabel, "qty": 1, "unit_price": 1_000}], tenders=[{"method": "cash", "amount": 26_000}])
        page = self.client.get(reverse("merchant-pos-refund", args=[sale.pk])).content.decode()
        for item in sale.invoice.items.all():
            box = page.split(f'name="restock_{item.pk}"')[1].split(">")[0]
            self.assertEqual("checked" in box, item.product_id == self.kabel.pk)


class BuyingTests(KitchenBase):
    """Rice is bought per sak and used per gram: the bill keeps what was paid, the books and the check stay clean."""

    def setUp(self):
        super().setUp()
        units.save_unit(self.beras, name="sak", factor=25_000)
        self.supplier = Supplier.objects.create(store=self.store, name="Toko Beras")

    def line(self, **kwargs):
        return {"sku": "BRS", "description": "Beras", "qty": D(2), "unit_price": D(312_345), "unit": "Sak", **kwargs}

    def test_bought_per_sak_for_cash(self):
        before = balance(self.store, INVENTORY)
        self.client.force_login(self.owner)
        self.client.post(reverse("merchant-cash-purchase") + f"?store={self.store.pk}", {"idem": "sak-1",
            "supplier_id": self.supplier.pk, "sku[]": ["BRS"], "description[]": ["Beras"], "qty[]": ["2"],
            "unit[]": ["sak"], "unit_price[]": ["312.345"], "warehouse": self.outlet.pk})
        bill = Bill.objects.get(store=self.store, supplier=self.supplier)
        item = bill.items.get()
        self.assertEqual((bill.total, bill.status, item.quantity, item.unit_price, item.line_total),
            (D(624_690), "paid", 50_000, D("12.49"), D(624_690)))
        self.assertEqual(self.held(self.beras), 60_000)
        self.assertEqual(balance(self.store, INVENTORY) - before, D(624_690))
        self.assertIn("2 sak", item.description)

    def test_the_bill_form_takes_a_unit_and_keeps_it_after_an_error(self):
        self.client.force_login(self.owner)
        url = reverse("merchant-bill-new") + f"?store={self.store.pk}"
        data = {"supplier_id": self.supplier.pk, "bill_date": "2026-12-01", "sku[]": ["BRS"],
            "description[]": ["Beras"], "qty[]": ["1"], "unit_price[]": ["300000"]}
        self.assertContains(self.client.post(url, {**data, "unit[]": ["karung"]}), "Satuan karung belum terdaftar")
        self.client.post(url, {**data, "unit[]": ["sak"]})
        self.assertEqual(Bill.objects.get(store=self.store).items.get().quantity, 25_000)

    def test_an_ingredient_is_added_in_one_step_and_bought_per_sack(self):
        self.client.force_login(self.owner)
        url = reverse("merchant-ingredients") + f"?store={self.store.pk}"
        form = {"name": "Gula", "sku": "GLA", "base": "gram", "pack": "sak", "pack_size": "50.000"}
        self.client.post(url, form)
        gula = Product.objects.get(store=self.store, sku="GLA")
        self.assertEqual((gula.price, gula.base_unit, units.factor(gula, "sak"), gula.cost_price), (0, "gram", 50_000, None))
        self.assertContains(self.client.post(url, form), "sudah dipakai")                  # a SKU stays unique
        self.assertContains(self.client.post(url, {**form, "sku": "GL2", "pack_size": ""}), "Isi satuan harus 2")
        self.assertFalse(Product.objects.filter(sku="GL2").exists())                        # all or nothing
        create_bill(self.store, supplier=self.supplier, bill_date=self.today, lines=[
            self.line(sku="GLA", description="Gula", qty=D(1), unit_price=D(800_000), unit="sak")])
        self.assertEqual(Bill.objects.get(store=self.store).items.get().unit_price, D(16))

    def test_an_unknown_unit_or_half_a_gram_is_refused(self):
        for line in (self.line(unit="karung"), self.line(sku="TLR", unit="sak")):
            with self.assertRaisesMessage(PayableError, "belum terdaftar"):
                create_bill(self.store, supplier=self.supplier, lines=[line], bill_date=self.today)
        self.assertFalse(Bill.objects.filter(store=self.store).exists())

    def test_goods_not_received_yet_count_at_the_amount_billed_and_go_back_at_it(self):
        bill = create_bill(self.store, supplier=self.supplier, lines=[self.line()], bill_date=self.today)
        self.assertEqual(goods_in_transit(self.store), D(624_690))
        receive_bill(bill, warehouse=self.outlet)
        note = create_debit_note(bill, quantities={bill.items.get().pk: 50_000}, reason="Berkutu", note_date=self.today)
        self.assertEqual(note.total, D(624_690))
        self.assertEqual(Bill.objects.get(pk=bill.pk).amount_due, 0)

    def test_a_month_of_grams_leaves_only_rounding_which_the_check_accepts(self):
        """Prices that never divide evenly; the drift stays inside the bound and the month's true-up books it."""
        start = inventory_rounding.difference(self.store)     # Kabel and Lampu start without an opening balance
        for price in (312_345, 298_770, 305_555, 319_999):
            buy_for_cash(self.store, supplier=self.supplier, lines=[self.line(qty=D(1), unit_price=D(price))],
                purchase_date=self.today, warehouse=self.outlet)
            self.serve(7)
        drift = abs(inventory_rounding.difference(self.store) - start)
        self.assertGreater(drift, 1)
        self.assertLess(drift, inventory_rounding.bound(self.store))
