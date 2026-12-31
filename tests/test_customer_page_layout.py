"""Halaman pelanggan: a card without data is left out, so the page has no empty holes (2026-12-31)."""
from decimal import Decimal

from django.urls import reverse
from test_sales_docs import Base

from apps.shops.models import Customer
from apps.tax.sales import create_sales_invoice


class CustomerPageLayoutTests(Base):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.owner)
        self.customer = Customer.objects.create(store=self.store, name="Toko Baru")

    def page(self, query=""):
        return self.client.get(reverse("merchant-customer-detail", args=[self.customer.pk]) + query)

    def test_a_customer_without_purchases_sees_one_message_and_the_terms(self):
        page = self.page()
        self.assertContains(page, "Belum ada pembelian")
        for gone in ("<h2>Produk favorit</h2>", "<h2>Channel pembelian</h2>", 'id="hist-filter"'):
            self.assertNotContains(page, gone)
        self.assertContains(page, 'name="payment_terms_days"', count=1)

    def test_a_customer_with_an_invoice_has_the_history_even_when_a_filter_finds_nothing(self):
        create_sales_invoice(self.store, buyer_name="Toko Baru", customer=self.customer, lines=[
            {"product": self.kabel, "qty": 1, "unit_price": Decimal(50000)}])
        for query in ("", "?q=tidak-ada"):
            page = self.page(query)
            self.assertContains(page, 'id="hist-filter"')
            self.assertContains(page, 'name="payment_terms_days"', count=1)
            self.assertNotContains(page, "Belum ada pembelian</b>")

    def test_every_product_opens_itself_and_the_invoices_it_was_bought_on(self):
        invoices = [create_sales_invoice(self.store, buyer_name="Toko Baru", customer=self.customer, lines=[
            {"product": self.kabel, "qty": qty, "unit_price": Decimal(50000)}]) for qty in (1, 2)]
        other = create_sales_invoice(self.store, buyer_name="Orang lain", lines=[
            {"product": self.kabel, "qty": 1, "unit_price": Decimal(50000)}])
        page = self.page()
        row = page.context["purchased"][0]
        self.assertEqual((row["units"], row["orders"], row["more"]), (3, 2, 0))
        self.assertEqual({item.order.invoice.pk for item in row["sales"]}, {i.pk for i in invoices})
        self.assertContains(page, reverse("merchant-product-detail", args=[self.kabel.pk]))
        for invoice in invoices:
            self.assertContains(page, reverse("merchant-invoice-detail", args=[invoice.pk]))
        self.assertNotContains(page, reverse("merchant-invoice-detail", args=[other.pk]))

    def test_payments_and_quotes_are_listed_with_their_links(self):
        from django.utils import timezone

        from apps.tax.models import CustomerReceipt, Quote
        today = timezone.localdate()
        quote = Quote.objects.create(store=self.store, customer=self.customer, number="QT-1", issued_on=today,
            buyer_name="Toko Baru", total=Decimal(70000))
        receipt = CustomerReceipt.objects.create(store=self.store, customer=self.customer, number="RC-1", date=today,
            buyer_name="Toko Baru", amount=Decimal(20000))
        page = self.page()
        self.assertContains(page, reverse("merchant-quote-detail", args=[quote.pk]))
        self.assertContains(page, reverse("merchant-receipt-detail", args=[receipt.pk]))

    def test_someone_who_may_not_open_invoices_gets_no_link_to_them(self):
        from django.contrib.auth.models import User

        from apps.shops.models import StoreStaff
        invoice = create_sales_invoice(self.store, buyer_name="Toko Baru", customer=self.customer, lines=[
            {"product": self.kabel, "qty": 1, "unit_price": Decimal(50000)}])
        helper = User.objects.create_user("cs-1")
        StoreStaff.objects.create(store=self.store, user=helper, role="customer_service")
        self.client.force_login(helper)
        page = self.page()
        self.assertEqual(page.status_code, 200)
        self.assertNotContains(page, reverse("merchant-invoice-detail", args=[invoice.pk]))
        self.assertNotContains(page, 'id="dokumen"')
