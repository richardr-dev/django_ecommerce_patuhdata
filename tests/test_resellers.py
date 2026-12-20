"""Reseller partners (2026-12-20, user: "I want to do the partner program", reseller partners).

Worked example: partner CV Maju at 20%. Its client Klien Maju pays a Pro bill of Rp300.000 last month and
Rp300.000 this month, so CV Maju earned Rp60.000 last month (payable now) and Rp60.000 so far this month. The
platform's own client Klien Pusat pays Rp500.000 and earns CV Maju nothing."""
import datetime
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from apps.billing.models import Plan, SubscriptionInvoice
from apps.shops import resellers
from apps.shops.models import (
    PlatformLog,
    ResellerMember,
    ResellerPartner,
    ResellerPayout,
    Store,
    StoreStaff,
)
from apps.shops.provisioning import install

User = get_user_model()
D = Decimal


class ResellerTests(TestCase):
    def setUp(self):
        self.boss = User.objects.create_superuser("boss@x.id", "boss@x.id", "pw-boss-12345")
        self.owner_client = Client()
        self.owner_client.force_login(self.boss)
        self.mine = install(store_name="Klien Maju", slug="klien-maju", owner_name="A", owner_phone="081200000081")["store"]
        self.other = install(store_name="Klien Pusat", slug="klien-pusat", owner_name="B",
            owner_phone="081200000082")["store"]

    def _partner(self):
        reply = self.owner_client.post(reverse("platform-resellers"), {"name": "CV Maju", "commission_pct": "20",
            "email": "halo@maju.id"})
        partner = ResellerPartner.objects.get()
        self.assertRedirects(reply, reverse("platform-reseller", args=[partner.pk]), fetch_redirect_response=False)
        page = reverse("platform-reseller", args=[partner.pk])
        reply = self.owner_client.post(page, {"action": "member_add", "name": "Sari", "contact": "sari@maju.id"})
        self.assertContains(reply, "/books/invite/")
        self.sari = User.objects.get(username="sari@maju.id")
        self.owner_client.post(reverse("platform-company", args=[self.mine.pk]),
            {"section": "reseller", "reseller": partner.pk})
        self.mine.refresh_from_db()
        self.assertEqual(self.mine.reseller, partner)
        self.sari_client = Client()
        self.sari_client.force_login(self.sari)
        return partner

    def test_a_partner_sees_and_helps_only_its_own_clients(self):
        partner = self._partner()
        self.assertTrue(PlatformLog.objects.filter(action="reseller.created").exists())
        # Signing in lands on the Konsol, which lists only the partner's clients.
        self.sari.set_password("pw-sari-12345")
        self.sari.save()
        self.sari_client.force_login(self.sari)                 # a new password ends the old session
        login = Client().post(reverse("merchant-login"), {"username": "sari@maju.id", "password": "pw-sari-12345"})
        self.assertEqual(login.headers["Location"], reverse("platform-home"))
        home = self.sari_client.get(reverse("platform-home"))
        self.assertContains(home, "CV Maju")
        self.assertContains(home, "Komisi bulan ini")
        self.assertNotContains(home, "Galat sistem")
        listing = self.sari_client.get(reverse("platform-companies"))
        self.assertContains(listing, "Klien Maju")
        self.assertNotContains(listing, "Klien Pusat")
        self.assertEqual(self.sari_client.get(reverse("platform-company", args=[self.other.pk])).status_code, 404)
        page = self.sari_client.get(reverse("platform-company", args=[self.mine.pk]))
        self.assertContains(page, "Buka perusahaan ini")
        self.assertNotContains(page, "Zona bahaya")
        self.assertNotContains(page, "Ekspor semua data")
        # Plans, trials and anything that cannot be undone stay with the platform owner.
        for section in ("change_plan", "paid_period", "delete", "deactivate", "api_on", "export", "reseller"):
            self.sari_client.post(reverse("platform-company", args=[self.mine.pk]), {"section": section,
                "plan": "pro", "confirm": "klien-maju", "reason": "coba saja"})
        self.mine.refresh_from_db()
        self.assertTrue(self.mine.is_active)
        self.assertEqual(self.mine.reseller, partner)
        self.sari_client.post(reverse("platform-companies"), {"store": self.mine.pk, "trial_action": "end"})
        self.assertFalse(PlatformLog.objects.filter(actor=self.sari, action__startswith="trial").exists())
        for name in ("platform-plans", "platform-users", "platform-settings", "platform-errors", "platform-log"):
            self.assertEqual(self.sari_client.get(reverse(name)).status_code, 302, name)
        # Helping: open access to the own client, then work in its books under the banner.
        self.sari_client.post(reverse("platform-company", args=[self.mine.pk]), {"section": "partner_open",
            "role": "admin", "reason": "bantu impor produk"})
        self.assertTrue(StoreStaff.objects.filter(store=self.mine, user=self.sari).exists())
        books = self.sari_client.get(f"{reverse('merchant-dashboard')}?store={self.mine.pk}")
        self.assertContains(books, "sebagai partner platform")
        self.sari_client.post(reverse("platform-company", args=[self.other.pk]), {"section": "partner_open",
            "role": "admin", "reason": "bantu impor produk"})
        self.assertFalse(StoreStaff.objects.filter(store=self.other, user=self.sari).exists())
        # A client installed by the partner is the partner's, on the platform's trial length.
        self.sari_client.post(reverse("partner-install"), {"store_name": "Klien Baru", "slug": "klien-baru",
            "owner_name": "C", "owner_phone": "081200000083", "trial_days": "999"})
        new = Store.objects.get(slug="klien-baru")
        self.assertEqual(new.reseller, partner)
        self.assertTrue(new.trial_ends_at is None or new.trial_ends_at < timezone.now() + datetime.timedelta(days=400))
        # Taking the login away closes the access opened into clients too.
        self.owner_client.post(reverse("platform-reseller", args=[partner.pk]), {"action": "member_remove",
            "user": self.sari.pk})
        self.assertFalse(ResellerMember.objects.exists())
        self.assertFalse(StoreStaff.objects.filter(store=self.mine, user=self.sari).exists())
        self.assertEqual(self.sari_client.get(reverse("platform-home")).status_code, 302)

    def test_commission_worked_example(self):
        partner = self._partner()
        plan = Plan.objects.filter(price_monthly__gt=0).first() or Plan.objects.create(code="pro-t", name="Pro",
            price_monthly=300_000)
        now = timezone.now()
        last_month = (timezone.localdate().replace(day=1) - datetime.timedelta(days=1)).replace(day=1)
        last_paid = timezone.make_aware(datetime.datetime.combine(last_month + datetime.timedelta(days=9),
            datetime.time(10)))
        for store, amount, paid_at in ((self.mine, 300_000, last_paid), (self.mine, 300_000, now),
                (self.other, 500_000, now)):
            SubscriptionInvoice.objects.create(store=store, plan=plan, amount=amount, status="paid", paid_at=paid_at,
                provider="manual", kind="manual")
        summary = resellers.summary(partner)
        self.assertEqual((summary["this_month"], summary["unpaid"], summary["clients"]), (D(60_000), D(60_000), 1))
        page = self.sari_client.get(reverse("platform-commission"))
        self.assertContains(page, "Komisi saya")
        self.assertContains(page, "Klien Maju")
        self.assertNotContains(page, "Klien Pusat")
        self.assertNotContains(page, "Catat dibayar")
        detail = reverse("platform-reseller", args=[partner.pk])
        reply = self.owner_client.post(detail, {"action": "payout", "month": timezone.localdate().strftime("%Y-%m"),
            "reference": "BCA 1"})
        self.assertContains(reply, "setelah bulannya selesai")
        self.owner_client.post(detail, {"action": "payout", "month": last_month.strftime("%Y-%m"),
            "amount": "", "reference": "BCA 20/01"})
        payout = ResellerPayout.objects.get()
        self.assertEqual((payout.month, payout.earned, payout.amount), (last_month, D(60_000), D(60_000)))
        self.assertContains(self.owner_client.post(detail, {"action": "payout", "month": last_month.strftime("%Y-%m"),
            "reference": "BCA lagi"}), "sudah dicatat dibayar")
        self.assertEqual(resellers.summary(partner)["unpaid"], D(0))
        self.assertTrue(PlatformLog.objects.filter(action="reseller.commission_paid").exists())
