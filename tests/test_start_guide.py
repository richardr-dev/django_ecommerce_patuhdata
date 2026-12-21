"""Mulai di sini (2026-12-20, user: "set the onboarding so the client can onboard themselves like maybe the tutorial
with the indonesian step by step on how to"): a step-by-step guide whose steps tick themselves from the company's
data, linked from Beranda and the account menu, leaving out what the plan or the person cannot open."""
from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.urls import reverse

from apps.billing.models import Plan, Subscription
from apps.catalog.models import Product
from apps.shops.models import StoreStaff
from apps.shops.provisioning import install
from apps.tax.models import TaxProfile

User = get_user_model()


class StartGuideTests(TestCase):
    def setUp(self):
        done = install(store_name="Toko Baru", slug="toko-baru", owner_name="Ani", owner_phone="081200000091")
        self.store, self.owner = done["store"], done["owner"]
        self.client = Client()
        self.client.force_login(self.owner)
        self.url = reverse("merchant-start-guide")

    def test_the_guide_walks_through_and_ticks_from_data(self):
        page = self.client.get(self.url)
        self.assertContains(page, "Mulai di sini")
        self.assertContains(page, "Caranya:")
        for title in ("Lengkapi data perusahaan", "Masukkan produk, harga dan harga pokok", "Catat penjualan pertama",
                "Hubungkan toko marketplace", "Undang staf"):
            self.assertContains(page, title)
        self.assertContains(page, "Pertanyaan yang sering muncul")
        steps = {s.key: s for s in page.context["steps"]}
        self.assertFalse(steps["produk"].done)
        self.assertEqual(page.context["upcoming"].key, "profil")
        TaxProfile.objects.filter(store=self.store).update(address="Jl. Merdeka 1, Bandung")
        Product.objects.create(store=self.store, name="Kopi", sku="KOPI", price=50_000, cost_price=30_000)
        page = self.client.get(self.url)
        steps = {s.key: s for s in page.context["steps"]}
        self.assertTrue(steps["profil"].done and steps["produk"].done)
        self.assertNotEqual(page.context["upcoming"].key, "profil")
        self.assertContains(self.client.get(reverse("merchant-dashboard")), self.url)

    def test_starter_and_a_warehouse_hand_see_only_what_they_can_open(self):
        starter = Plan.objects.filter(code="free").first()
        if starter is not None:
            Subscription.objects.update_or_create(store=self.store, defaults={"plan": starter})
            keys = [s.key for s in self.client.get(self.url).context["steps"]]
            self.assertNotIn("saldo", keys)
            self.assertNotIn("pajak", keys)
            self.assertIn("produk", keys)
        hand = User.objects.create_user("gudang@x.id", "gudang@x.id", "pw-gudang-123")
        StoreStaff.objects.create(store=self.store, user=hand, role="warehouse")
        other = Client()
        other.force_login(hand)
        keys = [s.key for s in other.get(self.url).context["steps"]]
        self.assertNotIn("staf", keys)
        self.assertNotIn("email", keys)


class OwnerSummaryDefaultTests(TestCase):
    """User (2026-12-20, "owner email defaults"): a new company starts with the monthly sales summary switched on
    to the owner, by email and by WhatsApp through the company's own WhatsApp account."""

    def test_a_new_company_gets_the_monthly_summary_by_email_and_whatsapp(self):
        from unittest import mock

        from django.core import mail

        from apps.channels import digest
        from apps.channels.models import AnalysisDigest
        from apps.integrations.models import StoreWhatsAppSettings, WhatsAppMessage

        store = install(store_name="Toko WA", slug="toko-wa", owner_name="Budi", owner_phone="081200000092",
            owner_email="budi@toko.id")["store"]
        saved = AnalysisDigest.objects.get(store=store)
        self.assertEqual((saved.enabled, saved.frequency, saved.recipients), (True, "monthly", "budi@toko.id"))
        self.assertEqual(digest.whatsapp_numbers(saved), ["6281200000092"])
        # Without the company's WhatsApp account only the email goes, and the page is told why.
        self.assertEqual(digest.send(store, saved), 1)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("WhatsApp belum terhubung", AnalysisDigest.objects.get(pk=saved.pk).last_error)
        account = StoreWhatsAppSettings.objects.create(store=store, provider="fonnte")
        account.token = "tok-123"
        account.save()
        with mock.patch("apps.integrations.whatsapp.FonnteSender.send", return_value="msg-1") as sent:
            self.assertEqual(digest.send(store, saved), 2)
        self.assertEqual(sent.call_args.args[0], "6281200000092")
        self.assertIn("Ringkasan penjualan Toko WA", sent.call_args.args[1])
        self.assertTrue(WhatsAppMessage.objects.filter(store=store, kind="sales_summary", status="sent").exists())
        self.assertEqual(AnalysisDigest.objects.get(pk=saved.pk).last_error, "")
        # A phone-only owner: WhatsApp only, refused with the reason until the account is connected.
        phone_only = install(store_name="Toko HP", slug="toko-hp", owner_name="Cici", owner_phone="081200000093")["store"]
        only = AnalysisDigest.objects.get(store=phone_only)
        self.assertTrue(only.enabled)
        with self.assertRaisesMessage(digest.DigestError, "hubungkan dulu"):
            digest.send(phone_only, only)
        with self.assertRaisesMessage(digest.DigestError, "tidak valid"):
            digest.save_settings(phone_only, enabled=True, recipients="", weekday=0, whatsapp="12ab")


class GuidedTourTests(TestCase):
    """Tur panduan (2026-12-21, user: "like the guidance step by step with the black transparent with the circling
    the buttons"): every guide step has a tour; its pages hold the fields and buttons the tour rings."""

    def setUp(self):
        done = install(store_name="Toko Tur", slug="toko-tur", owner_name="Ani", owner_phone="081200000092")
        self.store, self.owner = done["store"], done["owner"]
        self.client = Client()
        self.client.force_login(self.owner)

    def test_each_guide_step_has_a_tour_whose_targets_are_on_its_page(self):
        import json
        import re

        from apps.orders import start_guide

        page = self.client.get(reverse("merchant-start-guide"))
        for step in page.context["steps"]:
            self.assertIn(step.key, start_guide.TOURS, step.key)
            self.assertContains(page, f'data-tour-start="{step.key}"')
        data = json.loads(re.search(r'id="pd-tour-data" type="application/json">(.*?)</script>',
                                    page.content.decode(), re.DOTALL).group(1))
        self.assertEqual(data["_guide"], reverse("merchant-start-guide"))
        pages = {}
        for key, items in start_guide.TOURS.items():
            for item in items:
                if item["optional"]:
                    continue
                if not item["target"]:   # a pointer to the page: the page itself must open
                    self.assertEqual(self.client.get(reverse(item["route"])).status_code, 200, key)
                    continue
                url = reverse(item["route"])
                if url not in pages:
                    pages[url] = self.client.get(url).content.decode()
                    self.assertIn('id="pd-tour-data"', pages[url])
                html = pages[url]
                # The ids, names and values the selector relies on are on the page (the browser does the rest).
                selector = item["target"].split(",")[0]
                for token in re.findall(r"#([\w-]+)", selector):
                    self.assertIn(f'id="{token}"', html, f"{key}: #{token} on {url}")
                for attr, value in re.findall(r"\[([\w-]+)=([\w-]+)\]", selector):
                    self.assertRegex(html, rf'{attr}="{value}"', f"{key}: [{attr}={value}] on {url}")

    def test_a_new_company_is_offered_the_short_tour_on_beranda(self):
        page = self.client.get(reverse("merchant-dashboard"))
        self.assertContains(page, 'data-tour-auto="intro"')
        self.assertContains(page, 'data-tour-start="intro"')
        self.assertContains(page, "js/tour.js")

    def test_only_new_people_and_new_companies_are_guided(self):
        from datetime import timedelta

        from django.utils import timezone

        from apps.shops.models import Store

        home = reverse("merchant-dashboard")
        page = self.client.get(home)
        self.assertContains(page, 'id="pd-setup-widget"')
        self.assertContains(page, 'data-tour-auto="intro"')
        self.assertNotContains(self.client.get(reverse("merchant-start-guide")), 'id="pd-setup-widget"')

        # An account of last month: no tour by itself (the buttons stay); the company is still new.
        User.objects.filter(pk=self.owner.pk).update(date_joined=timezone.now() - timedelta(days=30))
        page = self.client.get(home)
        self.assertNotContains(page, "data-tour-auto")
        self.assertContains(page, 'data-tour-start="intro"')
        self.assertContains(page, 'id="pd-setup-widget"')

        # A company running for more than a month (PT Sinar and every client before this): no checklist either.
        Store.objects.filter(pk=self.store.pk).update(created_at=timezone.now() - timedelta(days=40))
        self.assertNotContains(self.client.get(home), 'id="pd-setup-widget"')

    def test_a_new_warehouse_hand_gets_the_short_tour_but_not_the_setup_checklist(self):
        hand = User.objects.create_user(username="gudang-tur", password="x")
        StoreStaff.objects.create(store=self.store, user=hand, role="warehouse")
        client = Client()
        client.force_login(hand)
        page = client.get(reverse("merchant-stock"))
        self.assertNotContains(page, 'id="pd-setup-widget"')
        self.assertTrue(page.context["tour_new"])
