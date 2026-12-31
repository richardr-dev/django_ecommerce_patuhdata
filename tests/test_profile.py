"""Profil saya: every person sees and changes their own name, email and password, whatever their role.

Worked example: Rina (warehouse, one location) opens her profile although company-wide pages are closed for her. She
changes her name freely; a new email or password needs her present password; her other phone is signed out, the browser
she used stays in. A cashier, a reseller and a platform admin without a company get the same page on its own."""
from django.contrib.auth.models import User
from django.test import Client
from django.urls import reverse
from test_sales_docs import Base

from apps.catalog.models import Warehouse
from apps.shops.models import AuditLog, StoreStaff

HERE = "/books/akun/profil/"


class ProfileTests(Base):
    def setUp(self):
        super().setUp()
        self.rina = User.objects.create_user("081234567890", password="gudang-biru-26", first_name="Rina")
        self.member = StoreStaff.objects.create(store=self.store, user=self.rina, role="warehouse")
        self.client.force_login(self.rina)

    def post(self, **data):
        return self.client.post(HERE, data, follow=True)

    def test_every_role_opens_it_and_sees_their_own_pages(self):
        page = self.client.get(HERE)
        self.assertTemplateUsed(page, "merchant/profile.html")
        self.assertContains(page, "Rina")
        self.assertContains(page, "Gudang")
        self.assertNotIn("Neraca saldo", str(page.context["open_pages"]))
        for role, _label in StoreStaff._meta.get_field("role").choices:
            StoreStaff.objects.filter(pk=self.member.pk).update(role=role)
            self.client.force_login(self.rina)
            page = self.client.get(HERE)
            self.assertEqual(page.status_code, 200, role)
            self.assertTemplateUsed(page, "registration/profile.html" if role == "cashier" else "merchant/profile.html")
        self.client.force_login(self.owner)
        self.assertContains(self.client.get(HERE), "Pemilik")

    def test_limits_on_pages_and_locations_never_close_it(self):
        self.member.menu = ["merchant-stock"]
        self.member.save()
        self.member.sites.set(Warehouse.objects.filter(store=self.store)[:1])
        self.assertEqual(self.member.sites.count(), 1)
        self.client.force_login(self.rina)
        page = self.client.get(HERE)
        self.assertEqual(page.status_code, 200)
        self.assertEqual([link for group in page.context["open_pages"] for link in group["links"]], ["Stok gudang & toko"])
        self.assertEqual(self.client.get(reverse("merchant-account-security")).status_code, 200)

    def test_the_name_is_free_but_a_new_email_needs_the_password(self):
        self.assertContains(self.post(action="details", name="Rina Sari", email=""), "Profil disimpan")
        self.assertContains(self.post(action="details", name="Rina Sari", email="rina@contoh.test"), "kata sandi Anda sekarang")
        User.objects.create_user("lain@contoh.test")
        self.assertContains(self.post(action="details", name="Rina Sari", email="LAIN@contoh.test",
            password="gudang-biru-26"), "tidak bisa dipakai")
        self.rina.refresh_from_db()
        self.assertEqual((self.rina.first_name, self.rina.email), ("Rina Sari", ""))
        self.post(action="details", name="Rina Sari", email="rina@contoh.test", password="gudang-biru-26")
        self.rina.refresh_from_db()
        self.assertEqual((self.rina.email, self.rina.username), ("rina@contoh.test", "081234567890"))
        self.assertTrue(AuditLog.objects.filter(store=self.store, action="staff.profile_changed", actor=self.rina).exists())

    def test_a_new_password_ends_the_other_sessions(self):
        other = Client()
        other.force_login(self.rina)
        self.assertContains(self.post(action="password", current="salah", new="rak-merah-27", again="rak-merah-27"),
            "sekarang salah")
        self.assertContains(self.post(action="password", current="gudang-biru-26", new="123", again="123"), "terlalu")
        self.assertContains(self.post(action="password", current="gudang-biru-26", new="rak-merah-27", again="beda-27-xx"),
            "tidak sama")
        self.assertContains(self.post(action="password", current="gudang-biru-26", new="rak-merah-27",
            again="rak-merah-27"), "Kata sandi diganti")
        self.rina.refresh_from_db()
        self.assertTrue(self.rina.check_password("rak-merah-27"))
        self.assertEqual(self.client.get(HERE).status_code, 200)
        self.assertEqual(other.get(HERE).status_code, 302)

    def test_nobody_reaches_another_persons_profile(self):
        self.post(action="details", name="Rina", email="", user=self.owner.pk, id=self.owner.pk)
        self.owner.refresh_from_db()
        self.assertNotEqual(self.owner.first_name, "Rina")
        self.client.logout()
        self.assertEqual(self.client.get(HERE).status_code, 302)

    def test_a_platform_admin_without_a_company(self):
        self.client.force_login(User.objects.create_superuser("platform-admin", "admin@contoh.test", "platform-26-x"))
        page = self.client.get(HERE)
        self.assertTemplateUsed(page, "registration/profile.html")
        self.assertContains(page, reverse("two-factor-setup"))
        self.assertContains(self.post(action="details", name="Admin Baru", email="admin@contoh.test"), "Profil disimpan")
