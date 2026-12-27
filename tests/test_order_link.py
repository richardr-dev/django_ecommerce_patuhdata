"""Tautan pesan: a wholesale customer orders on their own page (tax/order_link.py, 2026-12-27).

Worked example (PPN 11%): Kabel Rp100.000, the customer's list Rp90.000, from 10 units Rp80.000; 100 on the shelf.
- 5 Kabel: 450.000 + PPN 49.500 = 499.500. 10 Kabel: 800.000 + 88.000 = 888.000.
- 120 Kabel may be ordered; nothing is held until the order is accepted, then 100 are held and 20 wait."""
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth.models import User
from django.urls import reverse
from test_sales_docs import Base, balance

from apps.accounting.ledger import COGS
from apps.accounting.models import JournalEntry
from apps.accounting.todo import todo_items
from apps.catalog.models import (
    InventoryLevel,
    PriceList,
    PriceListItem,
    Product,
    ProductVariant,
    WholesalePrice,
)
from apps.shops.models import AuditLog, Customer, Store
from apps.tax import order_link, sales_orders
from apps.tax.models import SalesOrder

D = Decimal


class OrderLinkBase(Base):
    def setUp(self):
        super().setUp()
        self.list = PriceList.objects.create(store=self.store, name="Reseller")
        PriceListItem.objects.create(price_list=self.list, product=self.kabel, price=D(90_000))
        WholesalePrice.objects.create(product=self.kabel, min_quantity=10, price=D(80_000))
        self.customer.price_list = self.list
        self.customer.phone = "0812000111"
        self.customer.save()
        self.url = reverse("order-link", args=[order_link.open_link(self.customer)])

    def send(self, seen, quantity=5, **extra):
        return self.client.post(self.url, {"step": "send", f"q_{self.kabel.pk}": quantity, "seen": seen, **extra})

    def level(self):
        return InventoryLevel.objects.get(product=self.kabel)


class CustomerPageTests(OrderLinkBase):
    def test_the_page_shows_this_customers_prices_and_never_the_stock_count(self):
        InventoryLevel.objects.filter(product=self.lampu).update(on_hand=0)
        InventoryLevel.objects.filter(product=self.kabel).update(on_hand=7331)
        page = self.client.get(self.url)
        self.assertContains(page, "Rp90.000")
        self.assertContains(page, "Mulai 10 pcs: Rp80.000")
        self.assertContains(page, "Menunggu stok", count=1)
        self.assertNotContains(page, "7331")
        self.assertNotContains(page, "7.331")
        self.assertEqual(page["Cache-Control"], "private, no-store")

    def test_check_then_send_makes_one_waiting_order_that_holds_and_books_nothing(self):
        check = self.client.post(self.url, {"step": "check", f"q_{self.kabel.pk}": "5", "notes": "Kirim pagi"})
        self.assertContains(check, "Rp499.500")
        self.assertFalse(SalesOrder.objects.exists())
        seen, key = str(check.context["sum"]["total"]), check.context["idem_key"]
        for _ in range(2):      # pressed twice
            self.assertRedirects(self.send(seen, idem=key, notes="Kirim pagi"), self.url + "?ok=1")
        order = SalesOrder.objects.get()
        self.assertEqual((order.status, order.via_link, order.customer, order.total, order.notes),
            ("new", True, self.customer, D("499500"), "Kirim pagi"))
        self.assertEqual(self.level().reserved, 0)
        self.assertFalse(JournalEntry.objects.filter(store=self.store).exists())
        self.assertEqual(sales_orders.backorder(self.store).count(), 0)
        self.assertTrue(AuditLog.objects.filter(action="sales_order.placed", actor=None).exists())
        self.assertContains(self.client.get(self.url), order.number)

    def test_the_price_comes_from_the_server(self):
        page = self.send("5", quantity=5, unit_price="1")
        self.assertContains(page, "Harga baru saja berubah")
        self.assertFalse(SalesOrder.objects.exists())
        self.send(page.context["sum"]["total"], quantity=5)
        self.assertEqual(SalesOrder.objects.get().lines.get().unit_price, D(90_000))

    def test_the_quantity_price(self):
        page = self.client.post(self.url, {"step": "check", f"q_{self.kabel.pk}": "10"})
        self.assertEqual(page.context["sum"]["total"], D(888_000))

    def test_wrong_quantities_are_named(self):
        for typed, says in (("", "Isi jumlah minimal"), ("0", "Isi jumlah minimal"), ("-3", "angka bulat"),
                ("1,5", "angka bulat"), ("999999999", "angka bulat")):
            with self.subTest(typed):
                self.assertContains(self.client.post(self.url, {"step": "check", f"q_{self.kabel.pk}": typed}), says)

    def test_goods_of_another_company_or_switched_off_are_ignored(self):
        other = Store.objects.create(owner=User.objects.create_user("other"), name="Lain", slug="lain")
        foreign = Product.objects.create(store=other, sku="X", name="Rahasia Lain", slug="x", price=1_000)
        Product.objects.filter(pk=self.lampu.pk).update(is_active=False)
        page = self.client.post(self.url, {"step": "check", f"q_{foreign.pk}": "1", f"q_{self.lampu.pk}": "1"})
        self.assertContains(page, "Isi jumlah minimal")
        self.assertNotContains(page, "Rahasia Lain")
        self.assertNotContains(page, "Lampu")

    def test_a_size_is_ordered_as_itself(self):
        size = ProductVariant.objects.create(product=self.lampu, name="5W", sku="LMP-5", stock=3, price=D(55_000))
        page = self.client.post(self.url, {"step": "check", f"q_v{size.pk}": "2"})
        self.send(page.context["sum"]["total"], quantity="", **{f"q_v{size.pk}": "2"})
        self.assertEqual(SalesOrder.objects.get().lines.get().variant, size)

    def test_a_closed_replaced_or_blocked_link_is_gone(self):
        self.assertEqual(self.client.get(reverse("order-link", args=["x" * 32])).status_code, 404)
        self.assertEqual(self.client.get("/p/x/").status_code, 404)
        new = reverse("order-link", args=[order_link.open_link(self.customer)])
        self.assertEqual(self.client.get(self.url).status_code, 404)
        Customer.objects.filter(pk=self.customer.pk).update(status="blocked")
        self.assertEqual(self.client.get(new).status_code, 404)
        Customer.objects.filter(pk=self.customer.pk).update(status="active")
        order_link.close_link(self.customer)
        self.assertEqual(self.client.get(new).status_code, 404)

    def test_a_browser_may_send_the_form(self):
        """With referrer "no-referrer" a browser posts ``Origin: null`` and the CSRF check refuses every order (found in
        the browser on 2026-12-27; the test client sends no Origin and did not notice)."""
        page = self.client.get(self.url)
        self.assertNotContains(page, "no-referrer")
        self.assertEqual(page["Referrer-Policy"], "same-origin")

    def test_a_shop_that_takes_no_orders_says_so(self):
        with patch("apps.tax.order_link.takes_orders", return_value=False):
            self.assertContains(self.client.get(self.url), "sedang tidak menerima pesanan")
            self.send("499500.00")
        self.assertFalse(SalesOrder.objects.exists())

    def test_a_leaked_link_cannot_fill_the_list(self):
        for _ in range(order_link.MAX_WAITING):
            order_link.place(self.customer, {str(self.kabel.pk): "5"}, seen_total=order_link.totals(
                self.store, order_link.basket(self.customer, {str(self.kabel.pk): "5"}))["total"])
        with self.assertRaisesMessage(order_link.OrderLinkError, "menunggu diterima"):
            order_link.place(self.customer, {str(self.kabel.pk): "5"}, seen_total="499500.00")


class CompanySideTests(OrderLinkBase):
    def setUp(self):
        super().setUp()
        self.order = order_link.place(self.customer, {str(self.kabel.pk): "120"}, seen_total=order_link.totals(
            self.store, order_link.basket(self.customer, {str(self.kabel.pk): "120"}))["total"])
        self.client.force_login(self.owner)
        self.page = reverse("merchant-sales-order-detail", args=[self.order.pk])

    def test_accept_deliver_and_invoice(self):
        self.assertContains(self.client.get(self.page), "Terima pesanan")
        self.assertContains(self.client.get(reverse("merchant-sales-orders") + "?tab=new"), self.order.number)
        self.assertIn("pesanan dari pelanggan menunggu diterima", [r["label"] for r in todo_items(self.store, self.today)])
        with self.assertRaises(sales_orders.SalesOrderError):       # not before it is accepted
            sales_orders.create_delivery(self.order, quantities={self.order.lines.get().pk: 1})
        self.assertContains(self.client.post(self.page, {"action": "accept"}, follow=True), "20 unit menunggu stok")
        self.assertEqual(self.level().reserved, 100)
        self.assertContains(self.client.post(self.page, {"action": "accept"}, follow=True), "sudah diterima")
        self.assertEqual(self.level().reserved, 100)
        self.order.refresh_from_db()
        delivery = sales_orders.create_delivery(self.order, quantities={self.order.lines.get().pk: 100})
        invoice = sales_orders.invoice_deliveries(self.order, [delivery])
        self.assertEqual(invoice.total, D(8_880_000))       # 100 x 80.000 + PPN
        self.assertEqual(balance(self.store, COGS), D(6_000_000))
        self.assertEqual((self.level().on_hand, self.level().reserved), (0, 0))
        self.client.logout()
        self.assertContains(self.client.get(self.url), "100 terkirim")

    def test_reject(self):
        self.client.post(self.page, {"action": "reject"})
        self.order.refresh_from_db()
        self.assertEqual((self.order.status, self.level().reserved), ("cancelled", 0))
        self.assertContains(self.client.post(self.page, {"action": "accept"}, follow=True), "sudah diterima atau dibatalkan")

    def test_an_open_order_cannot_be_rejected(self):
        self.client.post(self.page, {"action": "accept"})
        self.client.post(self.page, {"action": "reject"})
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, "open")

    def test_the_link_is_made_and_closed_on_the_customers_page(self):
        page, switch = (reverse(name, args=[self.customer.pk]) for name in ("merchant-customer-detail", "merchant-order-link"))
        self.assertContains(self.client.get(page), self.url)
        self.client.post(switch, {"action": "close"})
        self.assertContains(self.client.get(page), "Buat tautan pesan")
        self.client.post(switch, {"action": "open"})
        self.customer.refresh_from_db()
        self.assertContains(self.client.get(page), self.customer.order_token)

    def test_staff_who_only_read_get_no_link(self):
        reader = User.objects.create_user("reader")
        StaffMember = self.store.staff_members.model
        StaffMember.objects.create(store=self.store, user=reader, role="viewer")
        self.client.force_login(reader)
        self.assertNotContains(self.client.get(reverse("merchant-customer-detail", args=[self.customer.pk])), "Tautan pesan")
        self.assertIn(self.client.post(reverse("merchant-order-link", args=[self.customer.pk]), {"action": "close"}).status_code, (403, 404))
        self.customer.refresh_from_db()
        self.assertTrue(self.customer.order_token)

    def test_a_plan_without_sales_orders_has_no_link(self):
        with patch("apps.billing.modules.full_books", return_value=False):
            self.assertNotContains(self.client.get(reverse("merchant-customer-detail", args=[self.customer.pk])), "Tautan pesan")
            self.assertFalse(order_link.takes_orders(self.store))
