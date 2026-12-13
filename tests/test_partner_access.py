"""Konsol partner › Akses partner & onboarding: a platform partner opens a client's company with a reason (logged in
the company's history and the platform log), works in the back office under a banner, and closes it again; the
company page shows the setup steps, the products and invoices entered, and finds sizes entered twice."""
from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounting.controls import duplicate_variants
from apps.catalog.models import Product, ProductVariant
from apps.shops.models import AuditLog, PlatformLog, StoreStaff
from apps.shops.provisioning import install

User = get_user_model()


class PartnerAccessTests(TestCase):
    def setUp(self):
        self.partner = User.objects.create_superuser("partner@x.id", "partner@x.id", "pw-partner-1")
        self.client = Client()
        self.client.force_login(self.partner)
        done = install(store_name="Klien Sepatu", slug="klien-sepatu", owner_name="Pemilik", owner_phone="081200000071")
        self.store = done["store"]
        self.page = reverse("platform-company", args=[self.store.pk])

    def test_open_work_and_close(self):
        # Without access the books are closed to the partner.
        self.assertEqual(self.client.get(reverse("merchant-dashboard")).status_code, 302)
        page = self.client.get(self.page)
        self.assertContains(page, "Buka perusahaan ini")
        self.assertContains(page, "Kesiapan pembukuan")
        # A reason is required.
        self.client.post(self.page, {"section": "partner_open", "role": "admin", "reason": "x"})
        self.assertFalse(StoreStaff.objects.filter(store=self.store, user=self.partner).exists())
        reply = self.client.post(self.page, {"section": "partner_open", "role": "admin",
            "reason": "bantu impor produk"})
        self.assertRedirects(reply, f"{reverse('merchant-dashboard')}?store={self.store.pk}", fetch_redirect_response=False)
        self.assertEqual(StoreStaff.objects.get(store=self.store, user=self.partner).role, "admin")
        opened = AuditLog.objects.get(store=self.store, action="partner.access_opened")
        self.assertEqual(opened.details["reason"], "bantu impor produk")
        self.assertTrue(PlatformLog.objects.filter(store=self.store, action="partner.access_opened").exists())
        home = self.client.get(f"{reverse('merchant-dashboard')}?store={self.store.pk}")
        self.assertContains(home, "sebagai partner platform")
        self.assertContains(self.client.get(self.page), "Tutup akses")
        self.client.post(self.page, {"section": "partner_close"})
        self.assertFalse(StoreStaff.objects.filter(store=self.store, user=self.partner).exists())
        self.assertTrue(AuditLog.objects.filter(store=self.store, action="partner.access_closed").exists())

    def test_a_staff_member_or_unknown_role_cannot_open(self):
        self.client.post(self.page, {"section": "partner_open", "role": "owner", "reason": "bantu impor produk"})
        self.assertFalse(StoreStaff.objects.filter(store=self.store, user=self.partner).exists())
        plain = User.objects.create_user("plain@x.id", "plain@x.id", "pw-plain-1")
        other = Client()
        other.force_login(plain)
        other.post(self.page, {"section": "partner_open", "role": "admin", "reason": "bantu impor produk"})
        self.assertFalse(StoreStaff.objects.filter(store=self.store, user=plain).exists())

    def test_sizes_entered_twice_are_found(self):
        shoe = Product.objects.create(store=self.store, name="Zenko Max", sku="M2601", price=998_000,
            cost_price=299_450)
        old = ProductVariant.objects.create(product=shoe, name="Black 36 / 36", sku="M2601-36-BLACK-36",
            attributes={"Varian": "Black 36", "Ukuran": "36"}, stock=0)
        ProductVariant.objects.create(product=shoe, name="Black / 36", sku="M2601-36-Black",
            attributes={"Warna": "Black", "Ukuran": "36"}, stock=0)
        ProductVariant.objects.create(product=shoe, name="Black / 37", sku="M2601-37-Black",
            attributes={"Warna": "Black", "Ukuran": "37"}, stock=0)
        ProductVariant.objects.create(product=shoe, name="White / 36", sku="W2601-36-White",
            attributes={"Warna": "White", "Ukuran": "36"}, stock=0)
        check = duplicate_variants(self.store, timezone.localdate(), {})
        self.assertEqual(check.status, "warn")
        self.assertEqual(len(check.items), 1)
        self.assertIn("M2601-36-BLACK-36", check.items[0])
        page = self.client.get(self.page + "?kontrol=1")
        self.assertContains(page, "warna + ukuran tercatat dua kali")
        self.assertContains(page, "Ada ukuran yang tercatat dua kali")
        self.assertContains(page, "perlu dicek")
        old.is_active = False
        old.save()
        self.assertEqual(duplicate_variants(self.store, timezone.localdate(), {}).status, "ok")


class ConsoleOnboardingTests(TestCase):
    def setUp(self):
        self.partner = User.objects.create_superuser("partner@x.id", "partner@x.id", "pw-partner-1")
        self.client = Client()
        self.client.force_login(self.partner)
        self.store = install(store_name="Klien Baju", slug="klien-baju", owner_name="Pemilik",
            owner_phone="081200000072")["store"]

    def test_dashboard_and_list_show_onboarding_and_open_access(self):
        home = self.client.get(reverse("platform-home"))
        self.assertContains(home, "Onboarding klien")
        self.assertContains(home, "Klien Baju")
        self.assertContains(home, "Perlu bantuan onboarding")
        self.assertContains(self.client.get(reverse("platform-companies")), "Onboarding")
        self.client.post(reverse("platform-company", args=[self.store.pk]),
            {"section": "partner_open", "role": "accountant", "reason": "cek data awal"})
        home = self.client.get(reverse("platform-home"))
        self.assertContains(home, "Akses partner terbuka")
        reply = self.client.post(reverse("platform-company", args=[self.store.pk]),
            {"section": "partner_close", "next": "home"})
        self.assertRedirects(reply, reverse("platform-home"), fetch_redirect_response=False)
        self.assertFalse(StoreStaff.objects.filter(store=self.store, user=self.partner).exists())

    def test_company_page_opens_without_a_tax_profile(self):
        from apps.tax.models import TaxProfile
        TaxProfile.objects.filter(store=self.store).delete()
        page = self.client.get(reverse("platform-company", args=[self.store.pk]))
        self.assertEqual(page.status_code, 200)

    def test_add_a_client_user_from_the_company_page(self):
        url = reverse("platform-company", args=[self.store.pk])
        page = self.client.post(url, {"section": "add_user", "name": "Sari", "contact": "sari@klien.id",
            "role": "finance"})
        self.assertContains(page, "ditambahkan ke")
        self.assertEqual(StoreStaff.objects.get(store=self.store, user__username="sari@klien.id").role, "finance")
        # The partner's own account is never added this way: the page says where access is opened instead.
        page = self.client.post(url, {"section": "add_user", "name": "Saya", "contact": "partner@x.id",
            "role": "admin"})
        self.assertContains(page, "Akses partner")
        self.assertFalse(StoreStaff.objects.filter(store=self.store, user=self.partner).exists())
