"""The invoice form refuses what would save wrong money, and fills what a client leaves empty the way the picker would
(2026-12-10, user: "sales invoice, search for the flaws and fix"). Before: a negative ongkir ended in a database error
page, an empty price made a Rp0 invoice marked Lunas, a discount above the lines made one too, a typed 31/12/2026 became
today, "1e3" became 13, a product with variants sold from its parent, and a Tempo invoice could have no due date."""
import uuid
from datetime import timedelta
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import Client, TestCase
from django.utils import timezone

from apps.catalog.models import InventoryLevel, Product, ProductVariant, Warehouse
from apps.shops.models import Store
from apps.tax.models import Invoice

URL = "/books/sales/invoices/new/"


class InvoiceFormGuardTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user("seller")
        self.store = Store.objects.create(owner=self.owner, name="Ruuma", slug="ruuma")
        self.warehouse = Warehouse.objects.create(store=self.store, name="Gudang Utama", code="MAIN")
        self.topi = Product.objects.create(store=self.store, sku="TOPI", slug="topi", name="Topi", price=69000,
            cost_price=20000)
        InventoryLevel.objects.create(warehouse=self.warehouse, product=self.topi, on_hand=50)
        self.kaos = Product.objects.create(store=self.store, sku="KAOS", slug="kaos", name="Kaos", price=89000)
        self.size = ProductVariant.objects.create(product=self.kaos, name="Hitam / M", sku="KAOS-M", price=95000)
        self.client = Client()
        self.client.force_login(self.owner)
        self.today = timezone.localdate()

    def post(self, *, product="", text="", qty="1", price="50000", **fields):
        data = {"idem": uuid.uuid4().hex, "buyer_name": "Budi", "phone": "0812", "address": "Jl. A",
            "channel": "manual", "payment_status": "paid", "issued_on": self.today.isoformat(),
            "product[]": [product], "description[]": [text], "qty[]": [qty], "unit_price[]": [price],
            "line_discount[]": [""], "unit[]": [""], "note[]": [""], "code[]": [""], **fields}
        reply = self.client.post(URL, data)
        made = Invoice.objects.filter(store=self.store).order_by("-created_at").first()
        return reply, made

    def refused(self, reply, text):
        self.assertEqual(reply.status_code, 200)
        self.assertIn(text, " ".join(str(m) for m in reply.context["messages"]))
        self.assertFalse(Invoice.objects.filter(store=self.store).exists())

    def test_wrong_figures_are_refused_with_a_message(self):
        topi = str(self.topi.pk)
        self.refused(self.post(product=topi, shipping="-5000")[0], "Ongkir tidak boleh negatif")
        self.refused(self.post(product=topi, discount="999999")[0], "Diskon invoice melebihi")
        self.refused(self.post(product=topi, price="1e3")[0], "Angka tidak terbaca")
        self.refused(self.post(product=topi, qty="abc")[0], "Angka tidak terbaca")
        self.refused(self.post(text="Jasa jahit", price="")[0], "Isi harga “Jasa jahit”")
        self.refused(self.post(product=str(self.kaos.pk))[0], "pilih ukuran/warnanya")
        self.refused(self.post(product=topi, issued_on="kemarin")[0], "Tanggal invoice tidak terbaca")
        far = (self.today + timedelta(days=40)).isoformat()
        self.refused(self.post(product=topi, issued_on=far)[0], "terlalu jauh ke depan")

    def test_a_credit_invoice_is_due_on_or_after_its_date(self):
        topi = str(self.topi.pk)
        before = (self.today - timedelta(days=3)).isoformat()
        self.refused(self.post(product=topi, payment_status="credit", due_date=before)[0], "tidak boleh sebelum")
        due = self.today + timedelta(days=14)
        reply, made = self.post(product=topi, payment_status="credit", due_date=due.strftime("%d/%m/%Y"))
        self.assertEqual(reply.status_code, 302)
        self.assertEqual(made.due_date, due)   # typed d/m/Y is read as that day, never month/day
        reply, made = self.post(product=topi, payment_status="credit")
        self.assertEqual(made.due_date, self.today + timedelta(days=30))   # no termin: the usual 30 days

    def test_an_empty_price_takes_the_catalog_price(self):
        self.store.allow_negative_stock = True   # the size has no stock yet; the owner may sell short
        self.store.save(update_fields=["allow_negative_stock"])
        self.size.cost_price = 40000
        self.size.save(update_fields=["cost_price"])
        reply, made = self.post(product=str(self.topi.pk), price="")
        self.assertEqual(reply.status_code, 302)
        self.assertEqual(made.total, Decimal(69000))
        reply, made = self.post(product=f"v{self.size.pk}", price="", qty="2")
        self.assertEqual(reply.status_code, 302)
        self.assertEqual(made.total, Decimal(190000))   # the size's own price

    def test_a_typed_date_is_kept(self):
        day = self.today - timedelta(days=2)
        reply, made = self.post(product=str(self.topi.pk), issued_on=day.strftime("%d/%m/%Y"), price="55.000")
        self.assertEqual(reply.status_code, 302)
        self.assertEqual((made.issued_on, made.total), (day, Decimal(55000)))
