"""Batas diskon invoice (2026-12-10, sales gap list): a company may cap the discount on an invoice; above it only an
admin or manager may save, and the invoice's history says so.

Worked example: limit 12,5%. Topi 10 x Rp69.000 = Rp690.000 before discount; a line discount of Rp34.500 (5%) and an
invoice discount of Rp69.000 (10%) give 15%: refused for a sales clerk (ops), saved for the owner with
"invoice.discount_override" (15 / 12,5). Exactly 12,5% passes for anyone. Without a limit nothing is checked."""
import uuid
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from apps.catalog.models import InventoryLevel, Product, Warehouse
from apps.shops.models import AuditLog, Store, StoreStaff
from apps.tax import discount_limit
from apps.tax.models import Invoice

URL = "/books/sales/invoices/new/"


class DiscountLimitTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user("owner")
        self.clerk = User.objects.create_user("clerk")
        self.store = Store.objects.create(owner=self.owner, name="Ruuma", slug="ruuma")
        StoreStaff.objects.create(store=self.store, user=self.clerk, role="ops")
        warehouse = Warehouse.objects.create(store=self.store, name="Gudang Utama", code="MAIN")
        self.topi = Product.objects.create(store=self.store, sku="TOPI", slug="topi", name="Topi", price=69000,
            cost_price=20000)
        InventoryLevel.objects.create(warehouse=warehouse, product=self.topi, on_hand=100)
        self.today = timezone.localdate()

    def client_for(self, user):
        client = Client()
        client.force_login(user)
        return client

    def post(self, user, *, line_discount="34500", discount="69000", url=URL, **extra):
        data = {"idem": uuid.uuid4().hex, "buyer_name": "Budi", "phone": "0812", "address": "Jl. A",
            "channel": "manual", "payment_status": "paid", "issued_on": self.today.isoformat(),
            "product[]": [str(self.topi.pk)], "description[]": [""], "qty[]": ["10"], "unit_price[]": ["69000"],
            "line_discount[]": [line_discount], "unit[]": [""], "note[]": [""], "code[]": [""], "discount": discount,
            **extra}
        return self.client_for(user).post(url, data)

    def limit(self, value):
        self.store.max_invoice_discount_pct = Decimal(value) if value is not None else None
        self.store.save(update_fields=["max_invoice_discount_pct"])

    def test_worked_example(self):
        self.assertEqual(discount_limit.percent([{"qty": 10, "unit_price": 69000, "discount": 34500}], 69000),
            Decimal("15.00"))
        self.assertEqual(self.post(self.clerk).status_code, 302)          # no limit: nothing checked
        Invoice.objects.all().delete()
        self.limit("12.5")
        reply = self.post(self.clerk)
        self.assertEqual(reply.status_code, 200)
        self.assertIn("Diskon 15% melebihi batas diskon invoice 12,5%",
            " ".join(str(m) for m in reply.context["messages"]))
        self.assertFalse(Invoice.objects.exists())
        self.assertEqual(self.post(self.owner).status_code, 302)          # the owner may, and it is recorded
        invoice = Invoice.objects.get()
        log = AuditLog.objects.get(action="invoice.discount_override", object_id=str(invoice.pk))
        self.assertEqual((log.details["discount_percent"], log.details["limit_percent"]), ("15", "12,5"))
        self.assertEqual(self.post(self.clerk, line_discount="17250").status_code, 302)   # 2,5% + 10% = the limit

    def test_an_edit_is_refused_only_when_it_raises_the_discount_past_the_limit(self):
        self.limit("12.5")
        self.post(self.owner)                                              # 15%, with the owner's say-so
        invoice = Invoice.objects.get()
        edit = reverse("merchant-invoice-edit", args=[invoice.pk])
        reply = self.post(self.clerk, url=edit, payment_status="credit",
            due_date=self.today.isoformat(), notes="Dikirim Senin")
        self.assertEqual(reply.status_code, 302, "keeping what the invoice had is no new discount")
        reply = self.post(self.clerk, url=edit, discount="100000", payment_status="credit",
            due_date=self.today.isoformat())
        self.assertEqual(reply.status_code, 200)
        self.assertEqual(Invoice.objects.get().discount, Decimal(69000))

    def test_the_limit_is_set_on_daftar_harga_by_an_admin_or_manager(self):
        url = reverse("merchant-price-lists")
        page = self.client_for(self.owner).get(url)
        self.assertContains(page, "Batas diskon invoice")
        self.assertIn(self.client_for(self.clerk).post(url, {"action": "discount_limit",
            "max_invoice_discount_pct": "50"}).status_code, {403, 404})
        owner = self.client_for(self.owner)
        owner.post(url, {"action": "discount_limit", "max_invoice_discount_pct": "12,5"})
        self.store.refresh_from_db()
        self.assertEqual(self.store.max_invoice_discount_pct, Decimal("12.50"))
        owner.post(url, {"action": "discount_limit", "max_invoice_discount_pct": "150"})
        self.store.refresh_from_db()
        self.assertEqual(self.store.max_invoice_discount_pct, Decimal("12.50"))   # refused, kept
        owner.post(url, {"action": "discount_limit", "max_invoice_discount_pct": ""})
        self.store.refresh_from_db()
        self.assertIsNone(self.store.max_invoice_discount_pct)
        self.assertTrue(AuditLog.objects.filter(action="store.discount_limit_set").exists())
        form = self.client_for(self.clerk).get(URL)
        self.assertEqual((form.context["discount_limit"], form.context["may_override_discount"]), ("", False))
