"""Beranda: sales by the day of the sale, the money tiles, what to do first, and what to order."""
from datetime import date, timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import SimpleTestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from test_sales_docs import Base

from apps.catalog.models import InventoryLevel
from apps.channels import insights
from apps.orders import home
from apps.orders.models import Order
from apps.shops.models import StoreStaff
from apps.tax.posting import void_invoice

D = Decimal
HOME = "merchant-dashboard"


class UrgencyTests(SimpleTestCase):
    def rows(self, *tones):
        return [{"tone": tone, "label": str(i)} for i, tone in enumerate(tones)]

    def test_late_first_then_soon_and_the_order_within_is_kept(self):
        first, rest = home.by_urgency(self.rows("", "warn", "danger", "bad", "warn"))
        self.assertEqual([r["label"] for r in first], ["2", "3", "1", "4", "0"])
        self.assertEqual(rest, [])

    def test_the_rest_is_folded_but_never_one_row_alone(self):
        self.assertEqual([len(part) for part in home.by_urgency(self.rows(*[""] * 7))], [7, 0])
        self.assertEqual([len(part) for part in home.by_urgency(self.rows(*[""] * 9))], [6, 3])


class HomeTests(Base):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.owner)

    def page(self):
        return self.client.get(reverse(HOME))

    def staff(self, role):
        user = get_user_model().objects.create_user(f"home-{role}")
        StoreStaff.objects.create(store=self.store, user=user, role=role)
        self.client.force_login(user)

    def test_a_sale_counts_on_its_own_day_not_the_day_it_was_typed(self):
        self.invoice(kabel=2)                          # today, 200.000
        self.invoice(kabel=1, days_ago=1)              # typed today, sold yesterday
        sales = self.page().context["sales"]
        self.assertEqual((sales["today"]["amount"], sales["today"]["count"]), (D(200_000), 1))
        self.assertEqual((sales["yesterday"]["amount"], sales["yesterday"]["count"]), (D(100_000), 1))

    def test_a_void_invoice_is_not_a_sale(self):
        self.invoice(kabel=2)
        void_invoice(self.invoice(kabel=5), actor=self.owner)
        self.assertEqual(self.page().context["sales"]["today"]["amount"], D(200_000))

    def test_this_month_is_compared_with_the_same_days_of_last_month(self):
        def sold(day, kabel):
            self.invoice(kabel=kabel, days_ago=(self.today - day).days)
        month = self.today.replace(day=1) - timedelta(days=1)      # two whole months before today's
        sold(month.replace(day=10), 3)                 # this month
        before = month.replace(day=1) - timedelta(days=1)
        sold(before.replace(day=10), 2)                # the same days of the month before
        sold(before.replace(day=20), 7)                # later in that month: not compared
        result = home.sales(self.store, month.replace(day=15))
        self.assertEqual((result["month"]["amount"], result["earlier"]["amount"]), (D(300_000), D(200_000)))
        self.assertEqual((result["change"], result["earlier_to"]), (D(50), before.replace(day=15)))

    def test_the_31st_is_compared_with_the_whole_shorter_month(self):
        self.assertEqual(home.sales(self.store, date(2026, 3, 31))["earlier_to"], date(2026, 2, 28))

    def test_the_tiles_and_the_board_show_one_total(self):
        self.invoice(kabel=2)
        self.invoice(kabel=1, lampu=2, days_ago=1)
        sales = home.sales(self.store, self.today)
        board = insights.variant_dashboard(self.store, {"date_from": str(self.today), "date_to": str(self.today)},
            self.today)
        self.assertEqual(sales["today"]["amount"], board["revenue"])
        month = insights.variant_dashboard(self.store, {"date_from": str(self.today.replace(day=1)),
            "date_to": str(self.today)}, self.today)
        self.assertEqual((sales["month"]["amount"], sales["month"]["count"]), (month["revenue"], month["invoices"]))

    def test_money_names_what_is_late(self):
        late = self.invoice(kabel=1, days_ago=40, due_days=10)
        open_ = self.invoice(kabel=2)
        books = self.page().context["books"]
        self.assertEqual((books["ar"], books["ar_late"]), (late.amount_due + open_.amount_due, late.amount_due))
        self.assertContains(self.page(), "lewat jatuh tempo")

    def test_an_order_without_an_invoice_is_named(self):
        def order(key, status):
            Order.objects.create(store=self.store, customer_name="Ayu", phone="1", shipping_address="x",
                subtotal=D(1), total=D(1), status=status, idempotency_key=key)
        order("a", "paid")
        order("b", "pending")
        order("c", "cancelled")
        rows = {r["label"]: r for r in home.shop_actions(self.store, self.store.orders.all())}
        self.assertEqual(rows["pesanan belum dibuatkan invoice, jadi belum masuk penjualan"]["count"], 1)

    def test_what_to_order_is_the_restock_page_s_list(self):
        self.invoice(kabel=20)
        InventoryLevel.objects.filter(product=self.kabel).update(on_hand=3)
        reply = self.client.get(reverse(HOME), {"papan": "stok"})
        report = insights.restock(self.store, {}, self.today)
        urgent = [r["label"] for r in report["rows"] if r["state"] in ("habis", "segera")]
        self.assertEqual([r["label"] for r in reply.context["r"]["rows"]], urgent)
        self.assertEqual(urgent, ["Kabel"])
        self.assertContains(reply, "Sisa 3")
        self.assertNotContains(self.page(), "produk stoknya tinggal sedikit")      # one stock warning, not two

    def test_the_latest_sales_open_their_invoice(self):
        invoice = self.invoice(kabel=1)
        self.assertContains(self.page(), reverse("merchant-invoice-detail", args=[invoice.pk]))

    def test_the_warehouse_sees_no_money(self):
        self.invoice(kabel=1)
        self.staff("warehouse")
        page = self.page()
        self.assertEqual((page.context["sales"], page.context["books"], page.context["latest"]), (None, None, None))
        self.assertContains(page, "Perlu tindakan")
        self.assertEqual(self.client.get(reverse(HOME), {"papan": "stok"}).status_code, 404)

    def test_the_accountant_reads_the_figures(self):
        self.staff("accountant")
        page = self.page()
        self.assertIsNotNone(page.context["books"])
        self.assertIsNotNone(page.context["sales"])

    def test_queries_do_not_grow_with_sales(self):
        self.invoice(kabel=1, credit=False)
        self.page()
        with CaptureQueriesContext(connection) as before:
            self.page()
        for _ in range(4):
            self.invoice(kabel=1, credit=False)
        with CaptureQueriesContext(connection) as after:
            self.page()
        self.assertLessEqual(len(after), len(before) + 1)
