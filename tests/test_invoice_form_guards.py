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

    def test_a_sku_typed_without_picking_is_the_product_not_a_service(self):
        from apps.orders.models import OrderItem
        self.refused(self.post(text="KAOS", price="1000")[0], "pilih ukuran/warnanya")   # a parent's SKU
        reply, made = self.post(text="topi", price="")   # just the SKU, any case
        self.assertEqual(reply.status_code, 302)
        self.assertEqual(made.total, Decimal(69000))
        self.assertEqual(OrderItem.objects.get(order=made.order).product, self.topi)   # stock and HPP follow
        self.assertEqual(InventoryLevel.objects.get(product=self.topi).on_hand, 49)

    def test_a_typed_date_is_kept(self):
        day = self.today - timedelta(days=2)
        reply, made = self.post(product=str(self.topi.pk), issued_on=day.strftime("%d/%m/%Y"), price="55.000")
        self.assertEqual(reply.status_code, 302)
        self.assertEqual((made.issued_on, made.total), (day, Decimal(55000)))


class PaidIntoTests(TestCase):
    """"Diterima di" (2026-12-10): a Lunas invoice's money lands in the cash, bank or e-wallet account chosen, so cash
    balances and bank reconciliation agree. Before, every cash sale went to Kas (1100)."""

    def setUp(self):
        from apps.accounting.bank import add_bank_account
        self.owner = User.objects.create_user("seller")
        self.store = Store.objects.create(owner=self.owner, name="Ruuma", slug="ruuma")
        self.warehouse = Warehouse.objects.create(store=self.store, name="Gudang Utama", code="MAIN")
        self.topi = Product.objects.create(store=self.store, sku="TOPI", slug="topi", name="Topi", price=69000,
            cost_price=20000)
        InventoryLevel.objects.create(warehouse=self.warehouse, product=self.topi, on_hand=50)
        self.cash = add_bank_account(self.store, name="Kas toko", kind="cash")
        self.bca = add_bank_account(self.store, name="BCA", bank_name="BCA", account_number="123")
        self.client = Client()
        self.client.force_login(self.owner)

    def post(self, url=URL, **fields):
        data = {"idem": uuid.uuid4().hex, "buyer_name": "Budi", "phone": "0812", "address": "Jl. A",
            "channel": "manual", "payment_status": "paid", "issued_on": timezone.localdate().isoformat(),
            "product[]": [str(self.topi.pk)], "description[]": [""], "qty[]": ["1"], "unit_price[]": ["69000"],
            "line_discount[]": [""], "unit[]": [""], "note[]": [""], "code[]": [""], **fields}
        return self.client.post(url, data)

    def booked_to(self, invoice):
        from apps.accounting.ledger import live_entry
        payment = invoice.payments.get()
        entry = live_entry(self.store, "invoice_payment", payment.pk)
        return payment, {line.account.code for line in entry.lines.all() if line.debit}

    def test_a_cash_sale_lands_in_the_chosen_account_and_can_be_moved(self):
        page = self.client.get(URL)
        self.assertContains(page, "Diterima di")
        self.assertEqual(self.post(paid_to=str(self.bca.pk)).status_code, 302)
        invoice = Invoice.objects.get(store=self.store)
        payment, debited = self.booked_to(invoice)
        self.assertEqual((payment.bank_account, payment.method, invoice.status), (self.bca, "transfer", "paid"))
        self.assertEqual(debited, {self.bca.account.code})
        edit = f"/books/sales/invoices/{invoice.pk}/edit/"
        self.assertContains(self.client.get(edit), "Diterima di")
        reply = self.client.post(edit, {"buyer_name": "Budi", "issued_on": invoice.issued_on.isoformat(),
            "product[]": [str(self.topi.pk)], "description[]": [""], "qty[]": ["1"], "unit_price[]": ["69000"],
            "line_discount[]": [""], "unit[]": [""], "note[]": [""], "code[]": [""], "paid_to": str(self.cash.pk)})
        self.assertEqual(reply.status_code, 302)
        payment, debited = self.booked_to(invoice)
        self.assertEqual((payment.bank_account, payment.method), (self.cash, "cash"))
        self.assertEqual(debited, {self.cash.account.code})

    def test_credit_and_marketplace_sales_ignore_it(self):
        self.post(paid_to=str(self.bca.pk), payment_status="credit")
        self.assertFalse(Invoice.objects.get(store=self.store).payments.exists())
        self.post(paid_to=str(self.bca.pk), channel="shopee")
        payment = Invoice.objects.filter(store=self.store, status="paid").get().payments.get()
        self.assertEqual((payment.bank_account, payment.method), (None, "marketplace"))

    def test_banyak_invoice_shares_the_account_over_its_cards(self):
        card = {"c1-buyer_name": "Budi", "c1-payment_status": "paid", "c1-issued_on": timezone.localdate().isoformat(),
            "c1-product[]": [str(self.topi.pk)], "c1-description[]": [""], "c1-qty[]": ["2"],
            "c1-unit_price[]": ["69000"], "c1-line_discount[]": [""]}
        reply = self.client.post(URL, {"multi": "1", "idem": uuid.uuid4().hex, "card": ["1"], "channel": "manual",
            "paid_to": str(self.bca.pk), **card})
        self.assertEqual(reply.status_code, 302, reply.content.decode()[:300])
        payment = Invoice.objects.get(store=self.store).payments.get()
        self.assertEqual(payment.bank_account, self.bca)
