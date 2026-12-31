"""Two-step sign-in (2026-12-18, "continue these": back-office improvement 1; apps/shops/two_factor.py).

Worked example: the owner turns it on (scans the key, types the code, gets ten recovery codes). Signing in again,
the password alone opens nothing: every page leads to the code page until the app's code is typed; a code works
once; a recovery code works once; five wrong codes sign the person out. The owner then requires it of the team:
the admin Sari, at her next sign-in, can open only Keamanan akun until she sets it up. Sari loses her phone: the
owner resets it from Staf & akses. Every sign-in and failed attempt shows in the history."""
import json
import re
import time
from unittest import mock

from django.conf import settings
from django.contrib.auth.models import User
from django.core import mail
from django.core.cache import cache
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


class QrTests(Base):
    def test_the_code_scales_with_the_page_and_is_never_cut(self):
        """2026-12-31: with a fixed size and no viewBox the page showed only a part, and no phone could read it."""
        svg = tf.qr_svg(tf.otpauth_uri(tf.new_secret(), "seseorang.dengan.nama.panjang@perusahaan-contoh.test"))
        head = svg[:svg.index(">")]
        self.assertRegex(head, r'viewBox="0 0 (\d+) \1"')
        size, width = (int(re.search(p, head).group(1)) for p in (r'viewBox="0 0 (\d+)', r'width="(\d+)"'))
        self.assertEqual(width % size, 0)                                # whole pixels per square: no grey seams
        self.assertGreaterEqual(width // size, 4)
        self.assertEqual(svg.count("<svg"), svg.count("</svg>"))
        self.assertIn(tf.LOGO, svg)

    def test_the_app_shows_the_name_and_the_email(self):
        self.assertTrue(tf.otpauth_uri("ABC", "budi@toko.id").startswith(
            "otpauth://totp/Patuhdata:budi@toko.id?secret=ABC&issuer=Patuhdata"))


class ChangeTests(Base):
    """An open, unattended screen must not be enough to take the second step over (2026-12-31)."""
    page = "/books/akun/keamanan/"

    def setUp(self):
        super().setUp()
        self.owner.set_password("pemilik-rahasia-1")
        self.owner.save()
        self.client.force_login(self.owner)
        self.secret = tf.start(self.owner)
        with at(0):
            self.codes = tf.confirm(self.owner, self.secret, tf.code_at(self.secret, int(NOW // 30)))

    def test_moving_to_another_phone_needs_the_present_code(self):
        refused = self.client.post(self.page, {"action": "start"}, follow=True)
        self.assertContains(refused, "Kode salah")
        self.assertNotIn("tf_new_secret", self.client.session)
        self.client.post(self.page, {"action": "start", "code": self.codes[0]})        # the phone is lost: a recovery code
        new = self.client.session["tf_new_secret"]
        self.assertContains(self.client.get(self.page), "Batal, tetap pakai yang lama")
        self.client.post(self.page, {"action": "cancel"})
        self.assertNotIn("tf_new_secret", self.client.session)
        self.client.post(self.page, {"action": "start", "code": self.codes[1]})
        new = self.client.session["tf_new_secret"]
        with at(60):
            done = self.client.post(self.page, {"action": "confirm", "code": tf.code_at(new, int(NOW // 30) + 2)})
            self.assertEqual(len(done.context["shown_codes"]), 10)
        with at(90):
            self.assertIsNone(tf.check(self.owner, tf.code_at(self.secret, int(NOW // 30) + 3), use=False))

    def test_a_setup_begun_before_it_was_on_cannot_replace_it(self):
        session = self.client.session
        session["tf_new_secret"] = secret = tf.new_secret()
        session.save()
        with at(60):
            self.client.post(self.page, {"action": "confirm", "code": tf.code_at(secret, int(NOW // 30) + 2)})
        with at(90):
            self.assertEqual(tf.check(self.owner, tf.code_at(self.secret, int(NOW // 30) + 3), use=False), "code")

    def test_five_wrong_codes_on_the_page_sign_out(self):
        for _ in range(5):
            self.client.post(self.page, {"action": "start", "code": "000000"})
        self.assertNotIn("_auth_user_id", self.client.session)
        self.assertTrue(tf.active_for(self.owner))

    def test_other_devices_are_signed_out_and_this_one_stays(self):
        other, stranger = Client(), Client()
        other.force_login(self.owner)
        stranger.force_login(User.objects.create_user("orang-lain", password="x"))
        page = self.client.post(self.page, {"action": "others"}, follow=True)
        self.assertContains(page, "1 perangkat lain dikeluarkan")
        self.assertEqual(self.client.get(self.page).status_code, 200)
        self.assertEqual(other.get(self.page).status_code, 302)
        self.assertIn("_auth_user_id", stranger.session)

    def test_the_owner_sees_who_has_it_and_staff_do_not(self):
        sari = User.objects.create_user("sari", password="x", first_name="Sari Dewi")
        StoreStaff.objects.create(store=self.store, user=sari, role="finance")
        self.assertEqual(tf.team(self.store)[1], ["Sari Dewi"])
        self.assertContains(self.client.get(self.page), "Belum: <b>1</b> (Sari Dewi)")
        self.client.force_login(sari)
        self.assertNotContains(self.client.get(self.page), "Belum: <b>")

    def test_a_platform_admin_manages_it_without_a_company(self):
        admin = User.objects.create_superuser("platform-admin", "admin@contoh.test", "platform-rahasia-1")
        codes = tf_codes(admin)
        self.client.force_login(admin)
        session = self.client.session
        session["tf_pending"] = False
        session.save()
        setup = "/login/pasang-verifikasi/"
        self.assertContains(self.client.get(setup), "Verifikasi dua langkah aktif")
        fresh = self.client.post(setup, {"action": "codes", "password": "platform-rahasia-1", "code": codes[0]})
        self.assertEqual(len(fresh.context["codes"]), 10)
        codes = fresh.context["codes"]
        self.assertContains(self.client.post(setup, {"action": "start", "code": "000000"}), "Kode salah")
        self.assertContains(self.client.post(setup, {"action": "start", "code": codes[0]}), "<svg")
        self.client.post(setup, {"action": "cancel"})
        self.assertTrue(tf.active_for(admin))
        with override_settings(PLATFORM_TWO_FACTOR=True):
            self.assertContains(self.client.post(setup, {"action": "off", "password": "platform-rahasia-1",
                "code": codes[1]}), "tidak bisa dimatikan")
        self.client.post(setup, {"action": "off", "password": "platform-rahasia-1", "code": codes[1]})
        self.assertFalse(tf.active_for(admin))


def tf_codes(user):
    secret = tf.start(user)
    with at(0):
        return tf.confirm(user, secret, tf.code_at(secret, int(NOW // 30)))


class EmailCodeTests(Base):
    """The second step by email (2026-12-31, user: "add the security for sending otp to the email")."""
    def setUp(self):
        super().setUp()
        cache.clear()
        self.owner.set_password("pemilik-rahasia-1")
        self.owner.email = "pemilik@toko-contoh.id"
        self.owner.save()
        self.page = reverse("merchant-account-security")

    def code(self):
        return re.search(r"\b\d{6}\b", mail.outbox[-1].body).group()

    def later(self, seconds):
        return mock.patch("apps.shops.two_factor.time.time", return_value=time.time() + seconds)

    def turn_on(self):
        self.client.force_login(self.owner)
        self.client.post(self.page, {"action": "mail"})
        self.assertEqual(mail.outbox[-1].to, ["pemilik@toko-contoh.id"])
        self.assertContains(self.client.get(self.page), "Kami mengirim 6 angka")
        self.assertFalse(tf.active_for(self.owner))                              # not before the code is typed
        done = self.client.post(self.page, {"action": "mail_confirm", "code": self.code()})
        self.assertEqual(len(done.context["shown_codes"]), 10)
        return done.context["shown_codes"]

    def sign_in(self):
        self.client.logout()
        self.client.post("/login/", {"username": "sd-owner", "password": "pemilik-rahasia-1"})
        return self.client.get("/login/verifikasi/?next=/books/customers/")

    def test_a_sign_in_sends_a_code_that_works_once(self):
        self.turn_on()
        page = self.sign_in()
        self.assertContains(page, "pe••••@toko-contoh.id")
        self.assertNotContains(page, "pemilik@toko-contoh.id")
        self.assertEqual(len(mail.outbox), 2)
        code = self.code()
        self.assertNotIn(code, json.dumps(dict(self.client.session)))            # only its hash is kept
        self.assertNotIn(code, mail.outbox[-1].subject)
        self.assertEqual(self.client.get("/books/customers/").status_code, 302)
        self.client.get("/login/verifikasi/")                                    # opened again: no second email
        self.assertEqual(len(mail.outbox), 2)
        done = self.client.post("/login/verifikasi/", {"code": code, "next": "/books/customers/"})
        self.assertRedirects(done, "/books/customers/", fetch_redirect_response=False)
        self.assertEqual(self.client.get("/books/customers/").status_code, 200)
        self.assertTrue(SignInEvent.objects.filter(user=self.owner, kind=SignInEvent.EMAIL).exists())
        self.sign_in()
        self.assertContains(self.client.post("/login/verifikasi/", {"code": code}), "Kode salah")

    def test_a_code_expires_and_a_newer_one_replaces_it(self):
        self.turn_on()
        self.sign_in()
        old = self.code()
        self.assertContains(self.client.post("/login/verifikasi/", {"action": "resend"}), "Tunggu satu menit")
        self.assertEqual(len(mail.outbox), 2)
        with self.later(61):
            self.client.post("/login/verifikasi/", {"action": "resend"})
            self.assertEqual(len(mail.outbox), 3)
            if old != self.code():
                self.assertContains(self.client.post("/login/verifikasi/", {"code": old}), "Kode salah")
        with self.later(61 + tf.MAIL_LIFE + 1):
            self.assertContains(self.client.post("/login/verifikasi/", {"code": self.code()}), "Kode salah")

    def test_a_code_of_another_sign_in_opens_nothing_and_five_wrong_ones_sign_out(self):
        self.turn_on()
        self.sign_in()
        first = self.code()
        other = Client()
        other.post("/login/", {"username": "sd-owner", "password": "pemilik-rahasia-1"})
        other.get("/login/verifikasi/")
        if first != self.code():
            self.assertContains(other.post("/login/verifikasi/", {"code": first}), "Kode salah")
        wrong = "000000" if first != "000000" else "111111"
        for _ in range(5):
            out = self.client.post("/login/verifikasi/", {"code": wrong})
        self.assertEqual(out.status_code, 302)
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_without_email_nobody_turns_it_on_and_a_recovery_code_still_opens(self):
        codes = self.turn_on()
        with mock.patch("apps.shops.two_factor.send_mail", side_effect=RuntimeError("allowance is exhausted")):
            page = self.sign_in()
            self.assertContains(page, "Email tidak bisa dikirim sekarang")
            self.assertContains(page, "kode pemulihan")
            self.assertRedirects(self.client.post("/login/verifikasi/", {"code": codes[0]}), "/books/",
                fetch_redirect_response=False)
        tf.turn_off(self.owner)
        cache.clear()
        with mock.patch("apps.shops.two_factor.send_mail", return_value=0):
            refused = self.client.post(self.page, {"action": "mail"}, follow=True)
        self.assertContains(refused, "Email tidak bisa dikirim sekarang")
        self.client.post(self.page, {"action": "mail_confirm", "code": "123456"})
        self.assertFalse(tf.active_for(self.owner))

    def test_the_address_stays_when_the_contact_email_changes(self):
        self.turn_on()
        self.owner.email = "baru@toko-contoh.id"
        self.owner.save()
        self.sign_in()
        self.assertEqual(mail.outbox[-1].to, ["pemilik@toko-contoh.id"])

    def test_an_app_is_never_replaced_by_email_and_email_moves_to_an_app(self):
        self.turn_on()
        self.client.post(self.page, {"action": "mail_code"})
        self.client.post(self.page, {"action": "start", "code": self.code()})
        secret = self.client.session["tf_new_secret"]
        with at(0):
            self.client.post(self.page, {"action": "confirm", "code": tf.code_at(secret, int(NOW // 30))})
        self.assertEqual(tf.email_for(self.owner), "")
        sent = len(mail.outbox)
        refused = self.client.post(self.page, {"action": "mail"}, follow=True)
        self.assertContains(refused, "sudah aktif")
        self.assertEqual(len(mail.outbox), sent)
        with self.assertRaises(tf.TwoFactorError):
            tf.confirm_email(self.owner, {}, "123456")

    def test_turning_it_off_needs_the_password_and_a_code(self):
        self.turn_on()
        self.client.post(self.page, {"action": "off", "password": "pemilik-rahasia-1", "code": "000000"})
        self.assertTrue(tf.active_for(self.owner))
        self.client.post(self.page, {"action": "mail_code"})
        self.client.post(self.page, {"action": "off", "password": "pemilik-rahasia-1", "code": self.code()})
        self.assertFalse(tf.active_for(self.owner))

    def test_at_most_eight_emails_an_hour(self):
        self.client.force_login(self.owner)
        with at(0):                                                               # eight sign-ins, one more
            for _ in range(tf.MAIL_HOUR):
                tf.send_code(self.owner, {}, self.owner.email)
            with self.assertRaisesMessage(tf.TwoFactorError, "Terlalu banyak"):
                tf.send_code(self.owner, {}, self.owner.email)

    def test_a_platform_admin_sets_it_up_by_email(self):
        User.objects.create_superuser("platform-admin", "admin@toko-contoh.id", "platform-rahasia-1")
        self.client.post("/login/", {"username": "platform-admin", "password": "platform-rahasia-1"})
        setup = "/login/pasang-verifikasi/"
        self.assertContains(self.client.get(setup), "Kirim kode lewat email")
        self.assertContains(self.client.post(setup, {"action": "mail"}), "Ketik kode dari email")
        self.assertContains(self.client.post(setup, {"action": "mail_confirm", "code": "x"}), "Kode salah")
        done = self.client.post(setup, {"action": "mail_confirm", "code": self.code()})
        self.assertEqual(len(done.context["codes"]), 10)
