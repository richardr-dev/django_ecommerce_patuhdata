"""Semua perusahaan: a bookkeeper sees every company whose books they may read, worst first, and only those."""
from decimal import Decimal

from django.contrib.auth.models import User
from django.urls import reverse
from test_sales_docs import Base

from apps.accounting import portfolio
from apps.shops.models import Store, StoreStaff
from apps.tax.models import TaxProfile


class PortfolioTests(Base):
    def setUp(self):
        super().setUp()
        self.bookkeeper = User.objects.create_user("pembukuan", password="x")
        StoreStaff.objects.create(store=self.store, user=self.bookkeeper, role="bookkeeper")
        other_owner = User.objects.create_user("owner-2")
        self.tidy = Store.objects.create(owner=other_owner, name="CV Rapi", slug="cv-rapi")
        TaxProfile.objects.create(store=self.tidy)
        StoreStaff.objects.create(store=self.tidy, user=self.bookkeeper, role="accountant")
        self.hidden = Store.objects.create(owner=other_owner, name="PT Gudang", slug="pt-gudang")
        StoreStaff.objects.create(store=self.hidden, user=self.bookkeeper, role="warehouse")   # no books.view
        self.invoice(kabel=1, days_ago=40, due_days=30)          # late receivable at Toko Sales

    def test_only_companies_whose_books_they_read_worst_first(self):
        data = portfolio.build(self.bookkeeper, self.today)
        names = [r.store.name for r in data["rows"]]
        self.assertEqual(names[0], "Toko Sales")
        self.assertIn("CV Rapi", names)
        self.assertNotIn("PT Gudang", names)
        sales = data["rows"][0]
        self.assertEqual((sales.late_invoices, sales.late_receivable), (1, Decimal(111_000)))
        self.assertIn("1 invoice lewat jatuh tempo", sales.attention)

    def test_page_checks_and_sidebar(self):
        self.client.force_login(self.bookkeeper)
        page = self.client.get(reverse("merchant-portfolio"))
        self.assertEqual([r.store.name for r in page.context["p"]["rows"]], ["Toko Sales", "CV Rapi"])
        self.assertContains(page, reverse("merchant-portfolio-checks", args=[self.tidy.id]))
        cell = self.client.get(reverse("merchant-portfolio-checks", args=[self.tidy.id]))
        self.assertEqual(cell.status_code, 200)
        self.assertEqual(self.client.get(reverse("merchant-portfolio-checks", args=[self.hidden.id])).status_code, 404)

    def test_single_company_owner_sees_no_link(self):
        self.client.force_login(self.owner)
        page = self.client.get(reverse("merchant-dashboard"))
        self.assertNotContains(page, reverse("merchant-portfolio"))
