"""Gabung jadi varian: size SKUs folded into one product with sizes.

Worked example: SPT-41-BLK holds 10 at Rp200.000, SPT-42-BLK 5 at Rp210.000 (Rp3.050.000 of stock), SPT-45-BLK none
and sells for more. Merged into SPT-BLK: the variants carry the old SKUs, the same costs and the same units in the
same warehouse, so the stock value stays Rp3.050.000, every movement still explains every figure, and no journal
entry is made. The old products stay (history), switched off under SKU ``<sku>~<id>``."""
from decimal import Decimal

from django.urls import reverse
from test_sales_docs import Base

from apps.accounting.controls import merged_products
from apps.accounting.inventory import stock_valuation
from apps.accounting.models import JournalEntry, PurchaseOrder, PurchaseOrderLine, Supplier
from apps.catalog import variant_merge
from apps.catalog.models import InventoryLevel, Product, ProductVariant, Warehouse
from apps.channels.models import ChannelSku, SalesChannel
from apps.orders.models import InventoryMovement
from apps.orders.stock import receive_goods, record_opening_balances, stock_audit
from apps.orders.variant_stock import at
from apps.settlements.models import ConsignmentPartner, PartnerProductPrice
from apps.tax.posting import void_invoice
from apps.tax.sales import create_sales_invoice

D = Decimal


class MergeBase(Base):
    def setUp(self):
        super().setUp()
        record_opening_balances(self.store)
        self.gudang = Warehouse.objects.get(store=self.store)
        self.toko = Warehouse.objects.create(store=self.store, code="TK", name="Toko", priority=200)
        self.s41 = self.shoe("SPT-41-BLK", "Sepatu Lari Black 41", 500_000)
        self.s42 = self.shoe("SPT-42-BLK", "Sepatu Lari Black 42", 500_000)
        self.s45 = self.shoe("SPT-45-BLK", "Sepatu Lari Black 45", 550_000)
        receive_goods(store=self.store, product=self.s41, quantity=7, unit_cost=D(200_000), warehouse=self.gudang)
        receive_goods(store=self.store, product=self.s41, quantity=3, unit_cost=D(200_000), warehouse=self.toko)
        receive_goods(store=self.store, product=self.s42, quantity=5, unit_cost=D(210_000), warehouse=self.gudang)
        for product in (self.s41, self.s42, self.s45):
            product.refresh_from_db()

    def shoe(self, sku, name, price):
        return Product.objects.create(store=self.store, sku=sku, name=name, slug=sku.lower(), price=price,
            category=None, brand="Lari")

    def items(self):
        return [(self.s41, "41"), (self.s42, "42"), (self.s45, "45")]

    def merge(self, **kwargs):
        kwargs.setdefault("parent_name", "Sepatu Lari Black")
        kwargs.setdefault("parent_sku", "SPT-BLK")
        return variant_merge.merge(self.store, self.items(), actor=self.owner, **kwargs)

    def value(self):
        return sum(row["shelf_value"] for row in stock_valuation(self.store)["rows"] if row["sku"].startswith("SPT"))

class VariantMergeTests(MergeBase):
    def test_sizes_are_read_from_the_sku(self):
        self.assertEqual(variant_merge.split_sku("M2601-41-Black"), ("M2601-*-Black", "41"))
        self.assertEqual(variant_merge.split_sku("KAOS-XL"), ("KAOS-*", "XL"))
        self.assertEqual(variant_merge.split_sku("41-KAOS"), (None, ""))   # the first part is the model
        self.assertEqual(variant_merge.parent_sku_for("M2601-*-Black"), "M2601-Black")
        self.assertEqual(variant_merge.strip_size("Sepatu M2601 Black 41", "41"), "Sepatu M2601 Black")
        [group] = variant_merge.suggest_groups(self.store)
        self.assertEqual((group.parent_sku, group.parent_name), ("SPT-BLK", "Sepatu Lari Black"))
        self.assertEqual([size for _, size in group.members], ["41", "42", "45"])

    def test_merge_moves_units_at_the_same_cost_and_books_nothing(self):
        before, entries = self.value(), JournalEntry.objects.filter(store=self.store).count()
        self.assertEqual(before, D(3_050_000))
        parent = self.merge()
        self.assertEqual((parent.sku, parent.price, parent.brand), ("SPT-BLK", D(500_000), "Lari"))
        v41, v42, v45 = (ProductVariant.objects.get(product=parent, name=n) for n in ("41", "42", "45"))
        self.assertEqual((v41.sku, v41.stock, v41.cost_price, v41.price), ("SPT-41-BLK", 10, D(200_000), None))
        self.assertEqual((at(v41, self.gudang), at(v41, self.toko)), (7, 3))   # same warehouses
        self.assertEqual((v42.stock, v42.cost_price), (5, D(210_000)))
        self.assertEqual((v45.stock, v45.price), (0, D(550_000)))              # its own price kept
        self.assertEqual(self.value(), before)
        self.assertEqual(JournalEntry.objects.filter(store=self.store).count(), entries)
        self.assertEqual(stock_audit(self.store), [])
        self.s41.refresh_from_db()
        self.assertFalse(self.s41.is_active)
        self.assertEqual((self.s41.sku, self.s41.merged_into), (f"SPT-41-BLK~{self.s41.pk}", v41))
        self.assertEqual(sum(level.on_hand for level in InventoryLevel.objects.filter(product=self.s41)), 0)
        moves = InventoryMovement.objects.filter(source_type="variant_merge")
        self.assertEqual(sorted(moves.values_list("kind", flat=True)), ["transfer_in"] * 3 + ["transfer_out"] * 3)
        # The size now sells as the variant, at its cost.
        invoice = create_sales_invoice(self.store, lines=[{"product": parent, "variant": v41, "qty": 2,
            "unit_price": D(500_000)}], buyer_name="Budi")
        v41.refresh_from_db()
        self.assertEqual((v41.stock, invoice.items.get().variant), (8, v41))

    def test_what_reads_a_sku_follows_it(self):
        channel = SalesChannel.objects.create(store=self.store, platform="shopee", name="Shopee Lari")
        ChannelSku.objects.create(channel=channel, external_sku="SHP-41", product=self.s41)
        mitra = ConsignmentPartner.objects.create(store=self.store, name="ABShop")
        for product in (self.s41, self.s42):
            PartnerProductPrice.objects.create(partner=mitra, product=product, price=D(400_000))
        parent = self.merge()
        mapped = ChannelSku.objects.get(external_sku="SHP-41")
        self.assertEqual((mapped.product, mapped.variant.sku), (parent, "SPT-41-BLK"))
        self.assertEqual(PartnerProductPrice.objects.get(partner=mitra, product=parent).price, D(400_000))

    def test_refused_when_a_document_would_act_on_the_old_product(self):
        supplier = Supplier.objects.create(store=self.store, name="Pabrik")
        po = PurchaseOrder.objects.create(store=self.store, supplier=supplier, number="PO-1", order_date=self.today)
        PurchaseOrderLine.objects.create(po=po, product=self.s42, quantity=4, unit_cost=D(210_000))
        checked = variant_merge.plan(self.store, self.items(), parent_name="Sepatu", parent_sku="SPT-BLK")
        self.assertFalse(checked.ok)
        self.assertIn("pesanan pembelian", " ".join(checked.rows[1].problems))
        with self.assertRaises(variant_merge.MergeError):
            self.merge()
        self.s42.refresh_from_db()
        self.assertEqual((self.s42.sku, self.s42.is_active), ("SPT-42-BLK", True))   # nothing written

    def test_refused_parent_sku_and_conflicting_mitra_prices(self):
        self.assertIn("sama dengan SKU", " ".join(variant_merge.plan(self.store, self.items(),
            parent_name="X", parent_sku="spt-41-blk").errors))
        self.assertIn("sudah dipakai", " ".join(variant_merge.plan(self.store, self.items(), parent_name="X",
            parent_sku="KBL").errors))
        mitra = ConsignmentPartner.objects.create(store=self.store, name="ABShop")
        PartnerProductPrice.objects.create(partner=mitra, product=self.s41, price=D(400_000))
        PartnerProductPrice.objects.create(partner=mitra, product=self.s42, price=D(420_000))
        self.assertIn("Harga mitra ABShop", " ".join(variant_merge.plan(self.store, self.items(),
            parent_name="X", parent_sku="SPT-BLK").errors))

    def test_units_coming_back_to_an_old_sku_are_moved_on(self):
        sale = create_sales_invoice(self.store, lines=[{"product": self.s41, "qty": 2, "unit_price": D(500_000)}],
            buyer_name="Budi")
        parent = self.merge()
        self.assertEqual(merged_products(self.store, self.today, {}).status, "ok")
        void_invoice(sale, actor=self.owner)       # the old SKU gets its 2 units back
        check = merged_products(self.store, self.today, {})
        self.assertEqual(check.status, "warn")
        self.s41.refresh_from_db()
        [(product, units)] = variant_merge.leftovers(self.store)
        self.assertEqual((product, units), (self.s41, 2))
        self.assertEqual(variant_merge.sweep(self.s41, actor=self.owner), 2)
        v41 = ProductVariant.objects.get(product=parent, name="41")
        self.assertEqual(v41.stock, 10)
        self.assertEqual(merged_products(self.store, self.today, {}).status, "ok")
        self.assertEqual(stock_audit(self.store), [])

    def test_adding_a_size_to_a_product_that_has_sizes(self):
        parent = variant_merge.merge(self.store, [(self.s41, "41"), (self.s42, "42")], parent_name="Sepatu",
            parent_sku="SPT-BLK", actor=self.owner)
        checked = variant_merge.plan(self.store, [(self.s45, "41")], parent=parent)
        self.assertIn("dipakai dua kali", " ".join(checked.rows[0].problems))
        variant_merge.merge(self.store, [(self.s45, "45")], parent=parent, actor=self.owner)
        self.assertEqual(parent.variants.count(), 3)

    def test_page_suggests_checks_and_merges(self):
        self.client.force_login(self.owner)
        url = reverse("merchant-variant-merge")
        page = self.client.get(url)
        self.assertContains(page, "SPT-BLK")
        editor = self.client.get(url, {"key": "SPT-*-BLK"})
        self.assertContains(editor, "siap digabung")
        ids = f"{self.s41.pk},{self.s42.pk},{self.s45.pk}"
        data = {"ids": ids, "mode": "new", "parent_name": "Sepatu Lari Black", "parent_sku": "SPT-BLK",
            "action": "merge"}
        for product, name in self.items():
            data[f"use_{product.pk}"], data[f"name_{product.pk}"] = "1", name
        response = self.client.post(url, data)
        parent = Product.objects.get(store=self.store, sku="SPT-BLK")
        self.assertRedirects(response, reverse("merchant-entity-edit", args=("products", parent.pk)),
            fetch_redirect_response=False)
        self.assertEqual(parent.variants.count(), 3)


class ProductPageTests(MergeBase):
    """The product page (``merchant/product_form.html``) with real products: new, edit, a merged SKU."""

    def test_new_and_edit_pages_render_every_section(self):
        self.client.force_login(self.owner)
        page = self.client.get("/books/setup/products/new/")
        self.assertTemplateUsed(page, "merchant/product_form.html")
        for text in ("Informasi produk", "Dimensi &amp; atribut", "Detail marketplace", 'id="variants"',
                "Stok awal", "Simpan produk"):
            self.assertContains(page, text)
        page = self.client.get(f"/books/setup/products/{self.s41.pk}/")
        self.assertContains(page, "Harga mitra")
        self.assertContains(page, "Gabungkan jadi satu produk dengan ukuran")   # its siblings were found

    def test_a_merged_sku_says_where_it_went_and_saving_keeps_the_link(self):
        parent = self.merge()
        self.client.force_login(self.owner)
        self.s41.refresh_from_db()
        page = self.client.get(f"/books/setup/products/{self.s41.pk}/")
        self.assertContains(page, "sudah digabung jadi varian")
        reply = self.client.post(f"/books/setup/products/{self.s41.pk}/", {"name": self.s41.name,
            "slug": self.s41.slug, "sku": self.s41.sku, "price": "500000", "preorder_days": 1})
        self.assertEqual(reply.status_code, 302)
        self.s41.refresh_from_db()
        self.assertEqual(self.s41.merged_into.product, parent)
