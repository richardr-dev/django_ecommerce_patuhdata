"""Cek kemas (2026-12-17): before a parcel is closed the packer scans every piece of the invoice. The page shows each
goods line in pieces with every code a scanner reads; "Selesai" is checked again on the server (every line exactly what
was sold) and only logs who packed it. It books nothing and moves no stock."""
from decimal import Decimal

from django.contrib.auth.models import User
from django.urls import reverse
from test_sales_docs import Base

from apps.catalog.models import Product, ProductVariant, SkuAlias, Warehouse
from apps.orders.models import InventoryMovement, Order
from apps.orders.stock import receive_goods, record_opening_balances
from apps.shops.models import AuditLog, StoreStaff
from apps.tax import pack_check
from apps.tax.models import Invoice
from apps.tax.sales import create_sales_invoice

D = Decimal


class PackCheckTests(Base):
    def setUp(self):
        super().setUp()
        record_opening_balances(self.store)
        self.gudang = Warehouse.objects.get(store=self.store)
        self.shoe = Product.objects.create(store=self.store, sku="ZNK", name="Zenko", slug="zenko", price=998_000)
        self.b41 = ProductVariant.objects.create(product=self.shoe, name="Black / 41", sku="ZNK-41-Black",
            barcode="2000000000411", price=D(998_000), cost_price=D(299_450))
        self.b42 = ProductVariant.objects.create(product=self.shoe, name="Black / 42", sku="ZNK-42-Black",
            price=D(998_000), cost_price=D(299_450))
        for size in (self.b41, self.b42):
            receive_goods(store=self.store, product=self.shoe, variant=size, quantity=5, unit_cost=D(299_450),
                warehouse=self.gudang)
        SkuAlias.objects.create(store=self.store, alias="M2601-42", product=self.shoe, variant=self.b42)
        self.invoice = create_sales_invoice(self.store, buyer_name="Budi", actor=self.owner, lines=[
            {"variant": self.b41, "qty": 2, "unit_price": D(998_000)},
            {"variant": self.b42, "qty": 1, "unit_price": D(998_000)},
            {"description": "Ongkos pasang", "qty": 1, "unit_price": D(10_000)}])    # a service: nothing to scan
        Order.objects.filter(pk=self.invoice.order_id).update(external_order_id="2612170ABC", tracking_number="JNE123")
        self.packer = User.objects.create_user("packer", password="x")
        StoreStaff.objects.create(store=self.store, user=self.packer, role="warehouse")
        self.client.force_login(self.packer)
        self.url = reverse("merchant-pack-check-invoice", args=[self.invoice.pk])

    def ids(self):
        return {row["sku"]: row["id"] for row in pack_check.lines(self.invoice)}

    def test_the_order_is_found_by_invoice_number_order_number_or_resi(self):
        for text in (self.invoice.number, "2612170abc", "JNE123"):
            page = self.client.get(reverse("merchant-pack-check"), {"q": text})
            self.assertRedirects(page, self.url, fetch_redirect_response=False)
        self.assertContains(self.client.get(reverse("merchant-pack-check"), {"q": "TIDAKADA"}), "Tidak ada invoice")

    def test_the_page_lists_the_goods_in_pieces_with_every_code(self):
        rows = {row["sku"]: row for row in pack_check.lines(self.invoice)}
        self.assertEqual(set(rows), {"ZNK-41-Black", "ZNK-42-Black"})
        self.assertEqual((rows["ZNK-41-Black"]["expected"], rows["ZNK-41-Black"]["codes"]),
            (2, ["2000000000411", "znk-41-black"]))
        self.assertEqual(rows["ZNK-42-Black"]["codes"], ["m2601-42", "znk-42-black"])
        page = self.client.get(self.url)
        self.assertContains(page, 'id="pk-scan"')
        self.assertContains(page, 'data-codes="2000000000411|znk-41-black"')

    def test_a_matching_parcel_is_logged_and_a_wrong_one_refused(self):
        ids, moves = self.ids(), InventoryMovement.objects.count()
        wrong = self.client.post(self.url, {f"count_{ids['ZNK-41-Black']}": "1", f"count_{ids['ZNK-42-Black']}": "2"},
            follow=True)
        self.assertContains(wrong, "kurang 1")
        self.assertContains(wrong, "lebih 1")
        self.assertFalse(AuditLog.objects.filter(action="invoice.pack_checked").exists())
        done = self.client.post(self.url, {f"count_{ids['ZNK-41-Black']}": "2", f"count_{ids['ZNK-42-Black']}": "1"},
            follow=True)
        self.assertContains(done, "cocok: 3 barang")
        log = AuditLog.objects.get(action="invoice.pack_checked")
        self.assertEqual((log.actor, log.details["barang"]), (self.packer, "3"))
        self.assertEqual(InventoryMovement.objects.count(), moves)          # nothing moved, nothing booked
        self.assertContains(self.client.get(self.url), "Sudah dicek")

    def test_a_void_invoice_says_do_not_ship_and_finance_cannot_open_it(self):
        Invoice.objects.filter(pk=self.invoice.pk).update(status=Invoice.STATUS_VOID)
        self.assertContains(self.client.get(self.url), "Jangan kirim")
        with self.assertRaises(pack_check.PackError):
            pack_check.record(Invoice.objects.get(pk=self.invoice.pk), {}, actor=self.packer)
        clerk = User.objects.create_user("finance", password="x")
        StoreStaff.objects.create(store=self.store, user=clerk, role="finance")
        self.client.force_login(clerk)
        self.assertIn(self.client.get(self.url).status_code, (403, 404))
