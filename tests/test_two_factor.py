"""Two-step sign-in (2026-12-18, "continue these": back-office improvement 1; apps/shops/two_factor.py).

Worked example: the owner turns it on (scans the key, types the code, gets ten recovery codes). Signing in again,
the password alone opens nothing: every page leads to the code page until the app's code is typed; a code works
once; a recovery code works once; five wrong codes sign the person out. The owner then requires it of the team:
the admin Sari, at her next sign-in, can open only Keamanan akun until she sets it up. Sari loses her phone: the
owner resets it from Staf & akses. Every sign-in and failed attempt shows in the history."""
import re
from unittest import mock

from django.conf import settings
from django.contrib.auth.models import User
from django.core.management import call_command
from django.test import Client, override_settings
from django.urls import reverse
from test_sales_docs import Base

from apps.shops import two_factor as tf
from apps.shops.models import (
    AuditLog,
    ResellerMember,
    ResellerPartner,
    SignInEvent,
    StoreStaff,
    TwoFactor,
)

NOW = 1_800_000_000.0


def at(seconds):
    return mock.patch("apps.shops.two_factor.time.time", return_value=NOW + seconds)


class TotpTests(Base):
    def test_rfc_6238_vectors(self):
        secret = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"                  # "12345678901234567890"
        self.assertEqual(tf.code_at(secret, 59 // 30), "287082")
        self.assertEqual(tf.code_at(secret, 1111111109 // 30), "081804")
        self.assertEqual(tf.matching_step(secret, "287 082", now=59), 1)
        self.assertEqual(tf.matching_step(secret, "287082", now=59 + 30), 1)       # one step of drift
        self.assertIsNone(tf.matching_step(secret, "287082", now=59 + 90))
        self.assertIsNone(tf.matching_step(secret, "287082", after=1, now=59))      # never the same step twice


class TwoStepSignInTests(Base):
    def setUp(self):
        super().setUp()
        self.owner.set_password("pemilik-rahasia-1")
        self.owner.save()

    def turn_on(self, user=None, client=None):
        client = client or self.client
        client.force_login(user or self.owner)
        client.post(reverse("merchant-account-security"), {"action": "start"})
        secret = client.session["tf_new_secret"]
        with at(0):
            page = client.post(reverse("merchant-account-security"), {"action": "confirm",
                "code": tf.code_at(secret, int(NOW // 30))})
        self.assertContains(page, "Kode pemulihan")
        codes = [code for code in page.context["shown_codes"]]
        self.assertEqual(len(codes), 10)
        return secret, codes

    def sign_in(self, username="sd-owner", password="pemilik-rahasia-1"):
        self.client.logout()
        return self.client.post("/login/", {"username": username, "password": password})

    def test_the_password_alone_opens_nothing_until_the_code(self):
        secret, codes = self.turn_on()
        self.assertTrue(TwoFactor.objects.get(user=self.owner).active)
        self.assertNotIn(secret, TwoFactor.objects.get(user=self.owner).secret)      # kept encrypted
        self.sign_in()
        page = self.client.get("/books/marketplace/invoices/")
        self.assertRedirects(page, "/login/verifikasi/?next=/books/marketplace/invoices/", fetch_redirect_response=False)
        self.assertContains(self.client.get(page["Location"]), "Verifikasi dua langkah")
        with at(0):                                                                 # the step used at setup: no
            again = self.client.post("/login/verifikasi/", {"code": tf.code_at(secret, int(NOW // 30)),
                "next": "/books/marketplace/invoices/"})
        self.assertContains(again, "Kode salah")
        with at(30):
            done = self.client.post("/login/verifikasi/", {"code": tf.code_at(secret, int(NOW // 30) + 1),
                "next": "/books/marketplace/invoices/"})
        self.assertRedirects(done, "/books/marketplace/invoices/", fetch_redirect_response=False)
        self.assertEqual(self.client.get("/books/marketplace/invoices/").status_code, 200)
        # a recovery code works once
        self.sign_in()
        self.assertRedirects(self.client.post("/login/verifikasi/", {"code": codes[0].lower()}), "/books/",
            fetch_redirect_response=False)
        self.assertEqual(tf.codes_left(self.owner), 9)
        self.sign_in()
        self.assertContains(self.client.post("/login/verifikasi/", {"code": codes[0]}), "Kode salah")
        kinds = list(SignInEvent.objects.filter(user=self.owner).values_list("kind", flat=True))
        self.assertIn(SignInEvent.RECOVERY, kinds)
        self.assertIn(SignInEvent.CODE_FAILED, kinds)

    def test_five_wrong_codes_sign_out_and_a_wrong_password_is_recorded(self):
        self.turn_on()
        self.sign_in()
        for _ in range(4):
            self.assertContains(self.client.post("/login/verifikasi/", {"code": "000000"}), "Kode salah")
        out = self.client.post("/login/verifikasi/", {"code": "000000"})
        self.assertEqual(out.status_code, 302)
        self.assertNotIn("_auth_user_id", self.client.session)
        self.sign_in(password="salah")
        self.assertTrue(SignInEvent.objects.filter(user=self.owner, kind=SignInEvent.FAILED).exists())
        self.client.force_login(self.owner)
        self.client.session  # noqa: B018
        # the history lists them on Keamanan akun (once past the second step)
        session = self.client.session
        session["tf_pending"] = False
        session.save()
        self.assertContains(self.client.get(reverse("merchant-account-security")), "Kata sandi salah")

    def test_the_company_requires_it_and_the_owner_resets_a_lost_phone(self):
        sari = User.objects.create_user("sari@example.com", password="sari-rahasia-26")
        member = StoreStaff.objects.create(store=self.store, user=sari, role="admin")
        page = self.client
        page.force_login(self.owner)
        refused = page.post(reverse("merchant-account-security"), {"action": "require", "on": "1"}, follow=True)
        self.assertContains(refused, "untuk akun Anda sendiri lebih dulu")
        self.turn_on()
        page.post(reverse("merchant-account-security"), {"action": "require", "on": "1"})
        self.store.refresh_from_db()
        self.assertTrue(self.store.require_two_factor)
        self.assertTrue(AuditLog.objects.filter(store=self.store, action="security.two_factor_required").exists())
        # Sari's next sign-in: only Keamanan akun opens until she sets it up
        self.sign_in("sari@example.com", "sari-rahasia-26")
        self.assertRedirects(self.client.get("/books/marketplace/invoices/"), "/books/akun/keamanan/?wajib=1",
            fetch_redirect_response=False)
        self.assertContains(self.client.get("/books/akun/keamanan/?wajib=1"), "mewajibkan")
        self.client.post(reverse("merchant-account-security"), {"action": "start"})
        secret = self.client.session["tf_new_secret"]
        with at(0):
            self.client.post(reverse("merchant-account-security"), {"action": "confirm",
                "code": tf.code_at(secret, int(NOW // 30))})
        self.assertEqual(self.client.get("/books/marketplace/invoices/").status_code, 200)
        # required: she cannot switch it off
        with at(30):
            off = self.client.post(reverse("merchant-account-security"), {"action": "off",
                "password": "sari-rahasia-26", "code": tf.code_at(secret, int(NOW // 30) + 1)}, follow=True)
        self.assertContains(off, "tidak bisa dimatikan")
        self.assertTrue(tf.active_for(sari))
        # lost phone: the owner resets it
        self.client.force_login(self.owner)
        session = self.client.session
        session["tf_pending"] = False
        session.save()
        staff = self.client.get(reverse("merchant-staff-update", args=[member.pk]))
        self.assertContains(staff, "Reset dua langkah")
        self.client.post(reverse("merchant-staff-update", args=[member.pk]), {"action": "two_factor_reset"})
        self.assertFalse(tf.active_for(sari))
        self.assertTrue(AuditLog.objects.filter(store=self.store, action="staff.two_factor_reset").exists())

    def test_without_two_step_nothing_changes(self):
        self.sign_in()
        self.assertEqual(self.client.get("/books/marketplace/invoices/").status_code, 200)
        self.assertTrue(SignInEvent.objects.filter(user=self.owner, kind=SignInEvent.PASSWORD).exists())
        page = self.client.get(reverse("merchant-account-security"))
        self.assertContains(page, "Aktifkan verifikasi dua langkah")
        self.client.post(reverse("merchant-account-security"), {"action": "start"})
        page = self.client.get(reverse("merchant-account-security"))
        self.assertContains(page, "<svg")                                          # the QR code
        self.assertFalse(tf.active_for(self.owner))                                # not until the code is typed


@override_settings(PLATFORM_TWO_FACTOR=True)
class PlatformAdminTests(Base):
    """PLATFORM_TWO_FACTOR=1: a platform admin opens every company, so the second step is not a choice."""
    def setUp(self):
        super().setUp()
        self.admin = User.objects.create_superuser("platform-admin", "admin@contoh.test", "platform-rahasia-1")

    def sign_in(self):
        client = Client()
        client.post("/login/", {"username": "platform-admin", "password": "platform-rahasia-1"})
        return client

    def test_admin_without_a_company_sets_it_up_before_anything_opens(self):
        client = self.sign_in()
        for page in (reverse("platform-home"), "/platform-admin/", "/books/"):
            self.assertRedirects(client.get(page), "/login/pasang-verifikasi/", fetch_redirect_response=False)
        self.assertContains(client.get("/login/pasang-verifikasi/"), "Pasang verifikasi dua langkah")
        self.assertContains(client.post("/login/pasang-verifikasi/", {"code": "000"}), "Kode salah")
        self.assertFalse(tf.active_for(self.admin))
        secret = client.session["tf_new_secret"]
        with at(0):
            done = client.post("/login/pasang-verifikasi/", {"code": tf.code_at(secret, int(NOW // 30))})
        self.assertEqual(len(done.context["codes"]), 10)
        self.assertEqual(client.get(reverse("platform-home")).status_code, 200)

    def test_the_password_alone_cannot_register_another_phone(self):
        secret = tf.start(self.admin)
        with at(0):
            tf.confirm(self.admin, secret, tf.code_at(secret, int(NOW // 30)))
        thief = self.sign_in()
        for call in (thief.get, thief.post):
            self.assertTrue(call("/login/pasang-verifikasi/")["Location"].startswith("/login/verifikasi/"))
        self.assertNotIn("tf_new_secret", thief.session)
        self.assertTrue(tf.required_for(self.admin))                      # and it cannot be switched off on screen
        call_command("reset_two_step", "platform-admin", verbosity=0)     # phone and codes both lost: on the server only
        self.assertFalse(tf.active_for(self.admin))

    def test_company_people_do_not_use_the_admin_page(self):
        self.client.force_login(self.owner)
        self.assertRedirects(self.client.get("/login/pasang-verifikasi/"), reverse("merchant-account-security"),
            fetch_redirect_response=False)


class ReminderTests(Base):
    """The bell at the top right (2026-12-31, user: "just notify the user to setup the 2FA"): asks, never blocks."""
    def test_a_company_owner_is_asked_until_it_is_on(self):
        self.client.force_login(self.owner)
        page = self.client.get("/books/customers/")
        self.assertContains(page, 'id="nb"')
        self.assertContains(page, f'class="nb-go" href="{reverse("merchant-account-security")}"')
        session = self.client.session                                  # a session from before the bell existed
        del session["tf_remind"]
        session.save()
        self.assertContains(self.client.get("/books/customers/"), 'id="nb"')
        self.client.post(reverse("merchant-account-security"), {"action": "start"})
        secret = self.client.session["tf_new_secret"]
        with at(0):
            done = self.client.post(reverse("merchant-account-security"), {"action": "confirm",
                "code": tf.code_at(secret, int(NOW // 30))})
        self.assertNotContains(done, 'id="nb"')
        self.assertNotContains(self.client.get("/books/customers/"), 'id="nb"')
        tf.turn_off(self.owner)                                        # reset elsewhere: asked again from Keamanan akun on
        self.assertContains(self.client.get(reverse("merchant-account-security")), 'id="nb"')

    def test_a_demo_company_does_not_ask(self):
        self.store.is_demo = True
        self.store.save(update_fields=["is_demo"])
        self.client.force_login(self.owner)
        self.assertNotContains(self.client.get("/books/customers/"), 'id="nb"')

    def test_a_platform_admin_is_asked_but_not_held(self):
        User.objects.create_superuser("platform-admin", "admin@contoh.test", "platform-rahasia-1")
        self.client.post("/login/", {"username": "platform-admin", "password": "platform-rahasia-1"})
        home = self.client.get(reverse("platform-home"))
        self.assertContains(home, 'class="nb-go" href="/login/pasang-verifikasi/"')
        setup = self.client.get("/login/pasang-verifikasi/")
        self.assertContains(setup, "Nanti saja")
        self.assertNotContains(setup, "wajib")
        with at(0):
            self.client.post("/login/pasang-verifikasi/",
                {"code": tf.code_at(self.client.session["tf_new_secret"], int(NOW // 30))})
        self.assertNotContains(self.client.get(reverse("platform-home")), 'id="nb"')

    def test_a_reseller_sets_it_up_without_a_company(self):
        person = User.objects.create_user("mitra-jual", password="reseller-rahasia-1")
        partner = ResellerPartner.objects.create(name="Mitra Jual")
        ResellerMember.objects.create(partner=partner, user=person)
        self.client.force_login(person)
        self.assertContains(self.client.get(reverse("platform-home")), "/login/pasang-verifikasi/")
        self.assertContains(self.client.get("/login/pasang-verifikasi/"), "<svg")


class ContentPolicyTests(Base):
    def test_private_pages_load_scripts_from_ourselves_only(self):
        self.client.force_login(self.owner)
        page = self.client.get("/books/customers/")
        policy = page["Content-Security-Policy"]
        self.assertIn("script-src 'self' 'unsafe-inline' 'unsafe-eval';", policy)
        self.assertIn("frame-ancestors 'none'", policy)
        self.assertNotContains(page, '<script src="http')
        outside = re.compile(r'<script[^>]*src="(https?:)?//', re.IGNORECASE)
        for path in (settings.BASE_DIR / "templates").rglob("*.html"):
            if "storefront" not in path.parts:                       # the shop has the seller's own ad pixels
                self.assertIsNone(outside.search(path.read_text()), f"{path.name}: keep a copy in static/vendor/")
        self.assertIn("Content-Security-Policy", self.client.get("/login/verifikasi/", follow=True))
