"""A role that can open a list can open its rows (found by crawling every page as each role, 2026-12-12)."""
from decimal import Decimal

from django.contrib.auth.models import User
from django.urls import reverse
from test_sales_docs import Base

from apps.shops.models import StoreStaff


class ListAndRowAgreeTests(Base):
    def staff(self, role):
        user = User.objects.create_user(f"rp-{role}", password="x")
        StoreStaff.objects.create(store=self.store, user=user, role=role)
        self.client.force_login(user)
        return user

    def test_finance_opens_the_invoice_it_made_and_records_the_payment(self):
        self.staff("finance")
        invoice = self.invoice()
        page = reverse("merchant-invoice-detail", args=[invoice.pk])
        self.assertEqual(self.client.get(reverse("merchant-sales-invoices")).status_code, 200)
        self.assertEqual(self.client.get(page).status_code, 200)              # was 404: the list let it in, the row not
        self.client.post(page, {"action": "pay", "amount": str(invoice.total), "paid_on": self.today.isoformat(),
            "method": "transfer", "idem": "p1"})
        invoice.refresh_from_db()
        self.assertEqual(invoice.status, "paid")
        self.assertEqual(self.client.get(reverse("merchant-order-detail", args=[invoice.order_id])).status_code, 200)

    def test_ar_staff_reads_the_pdf_and_the_customer_and_warehouse_does_not_see_invoices(self):
        invoice = self.invoice()
        self.staff("ar_staff")
        self.assertEqual(self.client.get(reverse("merchant-invoice-pdf", args=[invoice.pk])).status_code, 200)
        self.assertEqual(self.client.get(reverse("merchant-customer-detail", args=[self.customer.pk])).status_code, 200)
        self.staff("warehouse")
        self.assertEqual(self.client.get(reverse("merchant-invoice-detail", args=[invoice.pk])).status_code, 404)
        self.assertEqual(Decimal(invoice.total), Decimal(222_000))
