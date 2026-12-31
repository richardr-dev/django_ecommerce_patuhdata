"""The owner sets a staff member's password: when adding them, or later from the Staf page.

Worked example: Devan adds Joko (0812…) as Warehouse with the password "gudang-sinar-26": Joko signs in with his
number and that password, no invite link is needed. Later Devan changes it; Joko's old password stops working. A
password that is too short is refused and nothing is made. An account that also works for another company keeps
its own password (only its person changes it), and the owner never changes their own password here.
"""
from django.contrib.auth.models import User
from django.urls import reverse
from test_sales_docs import Base

from apps.shops.models import AuditLog, Store, StoreStaff
from apps.shops.staff_views import PasswordError, set_staff_password


class StaffPasswordTests(Base):
    def invite(self, **extra):
        self.client.force_login(self.owner)
        data = {"name": "Joko", "contact": "081298765432", "role": "warehouse", **extra}
        return self.client.post(reverse("merchant-staff"), data)

    def test_the_owner_adds_a_staff_member_with_a_password(self):
        self.assertRedirects(self.invite(password="gudang-sinar-26"), reverse("merchant-staff"),
            fetch_redirect_response=False)
        joko = User.objects.get(username="081298765432")
        self.assertTrue(joko.check_password("gudang-sinar-26"))
        self.assertTrue(StoreStaff.objects.filter(store=self.store, user=joko, role="warehouse").exists())
        self.assertTrue(AuditLog.objects.filter(store=self.store, action="staff.password_set").exists())
        self.client.logout()
        self.assertTrue(self.client.login(username="081298765432", password="gudang-sinar-26"))

    def test_a_weak_password_makes_nothing(self):
        page = self.invite(password="123")
        self.assertEqual(page.status_code, 200)
        self.assertFalse(User.objects.filter(username="081298765432").exists())
        self.assertContains(page, "Joko")         # what was typed stays

    def test_without_a_password_the_invite_link_is_shown_as_before(self):
        page = self.invite()
        self.assertContains(page, "Salin link")
        self.assertFalse(User.objects.get(username="081298765432").has_usable_password())

    def test_the_owner_changes_it_later(self):
        self.invite()
        member = StoreStaff.objects.get(store=self.store, user__username="081298765432")
        url = reverse("merchant-staff-update", args=[member.id])
        self.assertContains(self.client.get(url), "Buat kata sandi")
        self.client.post(url, {"action": "password", "password": "rak-biru-2026", "password2": "rak-biru-20"})
        member.user.refresh_from_db()
        self.assertFalse(member.user.has_usable_password())          # not the same twice: nothing saved
        self.client.post(url, {"action": "password", "password": "rak-biru-2026", "password2": "rak-biru-2026"})
        member.user.refresh_from_db()
        self.assertTrue(member.user.check_password("rak-biru-2026"))
        self.client.post(url, {"action": "password", "password": "rak-merah-2027", "password2": "rak-merah-2027"})
        member.user.refresh_from_db()
        self.assertFalse(member.user.check_password("rak-biru-2026"))

    def test_an_account_of_another_company_keeps_its_own_password(self):
        sari = User.objects.create_user("sari@example.com", password="punya-sari-123")
        other = Store.objects.create(owner=User.objects.create_user("lain"), name="Lain", slug="lain")
        StoreStaff.objects.create(store=other, user=sari, role="viewer")
        member = StoreStaff.objects.create(store=self.store, user=sari, role="warehouse")
        with self.assertRaises(PasswordError):
            set_staff_password(self.store, member, "baru-sekali-99", actor=self.owner)
        page = self.client.get(reverse("merchant-staff-update", args=[member.id])) if self.client.force_login(self.owner) is None else None
        self.assertNotContains(page, f'data-open="pw-{member.id}"')
        page = self.invite(contact="sari@example.com", password="baru-sekali-99")
        self.assertContains(page, "perusahaan lain")
        sari.refresh_from_db()
        self.assertTrue(sari.check_password("punya-sari-123"))
