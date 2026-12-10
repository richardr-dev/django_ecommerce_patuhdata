"""Akses per lokasi: a staff member limited to some sites (warehouses / outlets) sees and changes only theirs.

Worked example: PT has Gudang (G1) and Cabang Bandung (BDG). Rina is admin limited to BDG. She sees BDG's invoices,
not G1's; opening a G1 invoice answers 404; Buku besar, Kas & bank and Pengaturan are closed to her (403) and gone
from her sidebar; an invoice she makes without choosing a location sells from BDG; she cannot pick G1. The owner
and staff without a site list keep every site.
"""
from decimal import Decimal

from django.contrib.auth.models import User
from django.urls import reverse
from test_sales_docs import Base

from apps.catalog.models import InventoryLevel, Warehouse
from apps.shops import sites
from apps.shops.models import AuditLog, StoreStaff
from apps.tax.invoice_form_views import InvoiceError, _warehouse
from apps.tax.sales import create_sales_invoice

D = Decimal


class SiteAccessTests(Base):
    def setUp(self):
        super().setUp()
        self.g1 = Warehouse.objects.get(store=self.store, code="G1")
        self.bdg = Warehouse.objects.create(store=self.store, code="BDG", name="Cabang Bandung", priority=2)
        InventoryLevel.objects.create(warehouse=self.bdg, product=self.kabel, on_hand=10)
        self.rina = User.objects.create_user("rina", password="x")
        self.member = StoreStaff.objects.create(store=self.store, user=self.rina, role="admin")
        sites.set_sites(self.store, self.member, [self.bdg.pk], actor=self.owner)
        self.budi = User.objects.create_user("budi-all", password="x")
        StoreStaff.objects.create(store=self.store, user=self.budi, role="admin")
        self.sold_g1 = self.sell(self.g1)
        self.sold_bdg = self.sell(self.bdg)

    def sell(self, warehouse):
        return create_sales_invoice(self.store, buyer_name="Budi", on_credit=True, warehouse=warehouse,
            lines=[{"product": self.kabel, "qty": 1, "unit_price": D(100_000)}])

    def login(self, user):
        self.client.force_login(user)

    def test_who_is_limited(self):
        self.assertIsNone(sites.allowed(self.owner, self.store))
        self.assertIsNone(sites.allowed(self.budi, self.store))            # no site list: every site
        self.assertEqual(sites.allowed(self.rina, self.store), {self.bdg.pk})
        self.assertTrue(AuditLog.objects.filter(store=self.store, action="staff.sites_changed").exists())

    def test_company_wide_pages_are_closed_and_hidden(self):
        self.login(self.rina)
        for name in ("merchant-trial-balance", "merchant-bank-accounts", "merchant-staff", "merchant-profit-loss"):
            page = self.client.get(reverse(name))
            self.assertEqual(page.status_code, 403, name)
            self.assertContains(page, "akses semua lokasi", status_code=403)
        self.assertRedirects(self.client.get(reverse("merchant-dashboard")), reverse("merchant-sales-invoices"),
            fetch_redirect_response=False)
        page = self.client.get(reverse("merchant-sales-invoices"))
        self.assertEqual(page.status_code, 200)
        nav = page.content.decode()
        self.assertNotIn(reverse("merchant-trial-balance"), nav)
        self.assertIn(reverse("merchant-stock"), nav)
        self.login(self.budi)
        self.assertEqual(self.client.get(reverse("merchant-trial-balance")).status_code, 200)

    def test_only_her_sites_invoices(self):
        self.login(self.rina)
        page = self.client.get(reverse("merchant-sales-invoices"))
        self.assertContains(page, self.sold_bdg.number)
        self.assertNotContains(page, self.sold_g1.number)
        self.assertEqual(self.client.get(reverse("merchant-invoice-detail", args=[self.sold_g1.pk])).status_code, 404)
        self.assertEqual(self.client.get(reverse("merchant-invoice-detail", args=[self.sold_bdg.pk])).status_code, 200)
        csv = self.client.get(reverse("merchant-invoices-csv")).content.decode()
        self.assertIn(self.sold_bdg.number, csv)
        self.assertNotIn(self.sold_g1.number, csv)
        self.login(self.owner)
        self.assertContains(self.client.get(reverse("merchant-sales-invoices")), self.sold_g1.number)

    def test_she_sells_from_her_site_only(self):
        self.assertEqual(_warehouse(self.store, "", self.rina), self.bdg)     # left empty: her only site
        with self.assertRaisesMessage(InvoiceError, "di luar akses"):
            _warehouse(self.store, str(self.g1.pk), self.rina)
        self.assertIsNone(_warehouse(self.store, "", self.owner))            # company-wide: priority order

    def test_stock_shows_and_changes_her_site_only(self):
        self.login(self.rina)
        page = self.client.get(reverse("merchant-stock"))
        self.assertEqual({w.pk for w in page.context["all_warehouses"]}, {self.bdg.pk})
        g1_level = InventoryLevel.objects.get(warehouse=self.g1, product=self.kabel)
        response = self.client.post(reverse("merchant-stock"), {"target_type": "level", "target_id": g1_level.pk,
            "stock": "5", "safety_stock": "0", "reason_code": "correction"})
        self.assertEqual(response.status_code, 404)
        g1_level.refresh_from_db()
        self.assertNotEqual(g1_level.on_hand, 5)
        # The page's own dialog posts the product and a warehouse: a site she may not use is never written to.
        self.client.post(reverse("merchant-stock"), {"target_type": "product", "target_id": self.kabel.pk,
            "warehouse": self.g1.pk, "stock": "5", "safety_stock": "0", "reason_code": "correction"})
        g1_level.refresh_from_db()
        self.assertNotEqual(g1_level.on_hand, 5)
        counts = self.client.get(reverse("merchant-stock-counts"))
        self.assertEqual([w.pk for w in counts.context["warehouses"]], [self.bdg.pk])

    def test_only_an_every_site_person_sets_sites(self):
        with self.assertRaises(sites.SiteError):
            sites.set_sites(self.store, self.member, [], actor=self.rina)    # she cannot widen her own access
        self.login(self.owner)
        self.client.post(reverse("merchant-staff-update", args=[self.member.pk]), {"action": "sites"})
        self.assertIsNone(sites.allowed(User.objects.get(pk=self.rina.pk), self.store))   # empty = every site
        self.assertContains(self.client.get(reverse("merchant-staff")), "Semua lokasi")

    def test_invite_with_a_site(self):
        self.login(self.owner)
        self.client.post(reverse("merchant-staff"), {"name": "Dewi", "contact": "dewi@example.com", "role": "ops",
            "sites": [self.bdg.pk]})
        dewi = StoreStaff.objects.get(store=self.store, user__username="dewi@example.com")
        self.assertEqual(list(dewi.sites.values_list("pk", flat=True)), [self.bdg.pk])
