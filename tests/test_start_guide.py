"""Mulai di sini (2026-12-20, user: "set the onboarding so the client can onboard themselves like maybe the tutorial
with the indonesian step by step on how to"): a step-by-step guide whose steps tick themselves from the company's
data, linked from Beranda and the account menu, leaving out what the plan or the person cannot open."""
from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.urls import reverse

from apps.billing.models import Plan, Subscription
from apps.catalog.models import Product
from apps.shops.models import AuditLog, StoreStaff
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
        self.assertFalse(steps["gudang"].done)          # only the Gudang Utama made at install, no address
        self.store.warehouses.update(address="Jl. Gudang 2, Bandung")
        steps = {s.key: s for s in self.client.get(self.url).context["steps"]}
        self.assertTrue(steps["gudang"].done)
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
                    self.assertEqual(self.client.get(start_guide._url(item["route"])).status_code, 200, key)
                    continue
                url = start_guide._url(item["route"])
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

    def test_the_tour_opens_the_phone_menu_before_pointing_into_it(self):
        """2026-12-24: on a phone the sidebar waits off the left edge, so the product tour ringed an empty spot and a
        press there opened whatever lay underneath. The script finds the sidebar by id and opens it by class."""
        from pathlib import Path

        from django.conf import settings

        page = self.client.get(reverse("merchant-start-guide")).content.decode()
        self.assertRegex(page, r'<aside class="pd-sidebar" id="pd-sidebar"[\s\S]*id="pd-nav"')
        script = (Path(settings.BASE_DIR) / "static/js/tour.js").read_text()
        self.assertIn('getElementById("pd-sidebar")', script)
        self.assertIn('classList.add("nav-open")', script)
        css = (Path(settings.BASE_DIR) / "static/css/merchant-shell.css").read_text()
        self.assertIn(".nav-open .pd-sidebar { transform: none; }", css)

    def test_the_tour_can_always_be_closed_without_a_keyboard(self):
        """2026-12-25, a tour that could not be closed on an iPad: the card has a close button, a tap on the dark part
        closes, and the card is kept inside the visible part of the screen."""
        from pathlib import Path

        from django.conf import settings

        script = (Path(settings.BASE_DIR) / "static/js/tour.js").read_text()
        self.assertIn('"pd-tour-close", stop', script)
        self.assertIn('s.addEventListener("click", stop)', script)
        self.assertIn("window.visualViewport", script)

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
        self.assertContains(page, 'id="pd-setup-slot"')
        self.assertContains(page, 'data-tour-auto="intro"')
        self.assertNotContains(self.client.get(reverse("merchant-start-guide")), 'id="pd-setup-slot"')
        widget = self.client.get(reverse("merchant-setup-widget"))   # the checklist, fetched after the page
        self.assertContains(widget, "Siapkan perusahaan")
        self.assertContains(widget, 'data-tour-start="profil"')

        # An account of last month: no tour by itself (the buttons stay); the company is still new.
        User.objects.filter(pk=self.owner.pk).update(date_joined=timezone.now() - timedelta(days=30))
        page = self.client.get(home)
        self.assertNotContains(page, "data-tour-auto")
        self.assertContains(page, 'data-tour-start="intro"')
        self.assertContains(page, 'id="pd-setup-slot"')

        # A company running for more than a month (PT Sinar and every client before this): no checklist either.
        Store.objects.filter(pk=self.store.pk).update(created_at=timezone.now() - timedelta(days=40))
        self.assertNotContains(self.client.get(home), 'id="pd-setup-slot"')
        self.assertEqual(self.client.get(reverse("merchant-setup-widget")).content.strip(), b"")

    def test_a_new_warehouse_hand_gets_the_short_tour_but_not_the_setup_checklist(self):
        hand = User.objects.create_user(username="gudang-tur", password="x")
        StoreStaff.objects.create(store=self.store, user=hand, role="warehouse")
        client = Client()
        client.force_login(hand)
        page = client.get(reverse("merchant-stock"))
        self.assertNotContains(page, 'id="pd-setup-slot"')
        self.assertTrue(page.context["tour_new"])


class FirstUseTests(TestCase):
    """Empty pages point the way (2026-12-21): a list the company never used says what it is for and how to fill
    it; once it holds one record, an empty filter shows the page's own message again."""

    def setUp(self):
        done = install(store_name="Toko Kosong", slug="toko-kosong", owner_name="Budi", owner_phone="081200000092")
        self.store, self.owner = done["store"], done["owner"]
        self.client = Client()
        self.client.force_login(self.owner)

    def test_a_new_company_is_told_how_to_fill_each_list(self):
        pages = {
            reverse("merchant-sales-invoices"): ("Belum ada penjualan", reverse("merchant-invoice-batch")),
            reverse("merchant-entity-list", args=["products"]): ("Belum ada produk",
                                                                  reverse("merchant-product-import")),
            reverse("merchant-customers"): ("Belum ada pelanggan", reverse("merchant-customer-import")),
            reverse("merchant-suppliers"): ("Belum ada supplier", reverse("merchant-supplier-import")),
        }
        for url, (title, way) in pages.items():
            page = self.client.get(url)
            self.assertContains(page, title, msg_prefix=url)
            self.assertContains(page, f'href="{way}"', msg_prefix=url)
            self.assertContains(page, reverse("merchant-start-guide"), msg_prefix=url)
        self.assertContains(self.client.get(reverse("merchant-sales-invoices")), 'data-tour-start="jual"')

    def test_a_filtered_empty_list_keeps_its_own_message(self):
        Product.objects.create(store=self.store, name="Kopi", sku="KOPI", price=50_000, cost_price=30_000)
        page = self.client.get(reverse("merchant-entity-list", args=["products"]), {"q": "tidak-ada"})
        self.assertNotContains(page, "Belum ada produk")
        self.assertContains(page, "Tidak ada produk yang cocok")


class SellingWaysTests(TestCase):
    """How the company sells (2026-12-21): asked once on Mulai di sini; the guide then shows the steps those ways
    need and leaves out the rest."""

    def setUp(self):
        done = install(store_name="Toko Cara", slug="toko-cara", owner_name="Citra", owner_phone="081200000093")
        self.store, self.owner = done["store"], done["owner"]
        self.client = Client()
        self.client.force_login(self.owner)
        self.url = reverse("merchant-start-guide")

    def keys(self, client=None):
        return [s.key for s in (client or self.client).get(self.url).context["steps"]]

    def test_the_guide_follows_how_the_company_sells(self):
        page = self.client.get(self.url)
        self.assertContains(page, "Bagaimana perusahaan Anda berjualan?")
        self.assertIn("marketplace", self.keys())
        self.assertNotIn("kasir", self.keys())

        self.client.post(self.url, {"action": "ways", "way": ["toko", "mitra", "grosir", "nonsense"]})
        self.store.refresh_from_db()
        self.assertEqual(self.store.selling_ways, ["toko", "grosir", "mitra"])
        steps = {s.key: s for s in self.client.get(self.url).context["steps"]}
        self.assertNotIn("marketplace", steps)
        self.assertTrue({"kasir", "mitra", "termin"} <= set(steps))
        self.assertFalse(steps["gudang"].optional)            # a shop with outlets must set its locations
        self.assertContains(self.client.get(self.url), "Cara berjualan: Toko fisik / outlet, Grosir / B2B")
        self.assertTrue(AuditLog.objects.filter(store=self.store, action="store.selling_ways_set").exists())

        self.client.post(self.url, {"action": "ways", "way": ["marketplace"]})
        steps = {s.key: s for s in self.client.get(self.url).context["steps"]}
        self.assertFalse(steps["marketplace"].optional)
        self.assertNotIn("kasir", steps)

    def test_only_someone_who_manages_settings_may_choose(self):
        hand = User.objects.create_user("g2@x.id", "g2@x.id", "pw-gudang-123")
        StoreStaff.objects.create(store=self.store, user=hand, role="warehouse")
        other = Client()
        other.force_login(hand)
        self.assertNotContains(other.get(self.url), "Bagaimana perusahaan Anda berjualan?")
        self.assertEqual(other.post(self.url, {"action": "ways", "way": ["toko"]}).status_code, 403)
        self.store.refresh_from_db()
        self.assertEqual(self.store.selling_ways, [])


class HelpPanelTests(TestCase):
    """Bantuan (2026-12-21): the top bar's "?" explains the page on screen and offers the tour, Mulai di sini and a
    WhatsApp line to the company's reseller, else the platform's sales number."""

    def setUp(self):
        done = install(store_name="Toko Bantu", slug="toko-bantu", owner_name="Dewi", owner_phone="081200000094")
        self.store, self.owner = done["store"], done["owner"]
        self.client = Client()
        self.client.force_login(self.owner)
        self.url = reverse("merchant-help")

    def test_the_panel_explains_the_page_and_its_detail_pages(self):
        self.assertContains(self.client.get(reverse("merchant-dashboard")), 'id="pd-help"')
        page = self.client.get(self.url, {"path": reverse("merchant-sales-invoices")})
        self.assertContains(page, "Invoice penjualan")
        self.assertContains(page, "Semua penjualan dari setiap channel")
        self.assertContains(page, 'data-tour-start="intro"')
        page = self.client.get(self.url, {"path": reverse("merchant-invoice-new")})
        self.assertContains(page, "Invoice penjualan")          # the form is claimed by its list
        self.assertContains(self.client.get(self.url, {"path": "/books/tidak-ada/"}), "Mulai di sini")
        self.assertEqual(self.client.get(self.url, {"path": "javascript:alert(1)"}).status_code, 200)

    def test_whatsapp_goes_to_the_reseller_else_the_platform(self):
        from apps.shops.models import PlatformSettings, ResellerPartner
        PlatformSettings.objects.update_or_create(pk=1, defaults={"sales_whatsapp": "0811-1111-111"})
        page = self.client.get(self.url, {"path": reverse("merchant-stock")})
        self.assertContains(page, "https://wa.me/628111111111?text=")
        self.assertContains(page, "Toko%20Bantu")
        partner = ResellerPartner.objects.create(name="Mitra Jaya", code="mitra-jaya", phone="+62 812 2222 333")
        self.store.reseller = partner
        self.store.save(update_fields=["reseller"])
        page = self.client.get(self.url, {"path": reverse("merchant-stock")})
        self.assertContains(page, "https://wa.me/628122222333?text=")
        self.assertContains(page, "Mitra Jaya, partner Anda")


class PracticeCompanyTests(TestCase):
    """Coba dulu dengan data contoh (2026-12-21): one practice company per person, filled with sample data, that
    never touches their own books."""

    def test_a_practice_company_is_made_once_and_kept_apart(self):
        from apps.shops.models import Store
        from apps.tax.models import Invoice
        done = install(store_name="Toko Latih", slug="toko-latih", owner_name="Eka", owner_phone="081200000095")
        store, owner = done["store"], done["owner"]
        client = Client()
        client.force_login(owner)
        url = reverse("merchant-start-guide")
        self.assertContains(client.get(url), "Coba dengan data contoh")
        response = client.post(url, {"action": "practice"})
        practice = Store.objects.get(is_demo=True, staff_members__user=owner)
        self.assertEqual(response.url, f"{reverse('merchant-dashboard')}?store={practice.pk}")
        self.assertEqual(practice.name, "Latihan Toko Latih")
        self.assertTrue(Invoice.objects.filter(store=practice).exists())
        self.assertFalse(Invoice.objects.filter(store=store).exists())
        client.post(url, {"action": "practice"})
        self.assertEqual(Store.objects.filter(is_demo=True, staff_members__user=owner).count(), 1)
        self.assertContains(client.get(url, {"store": store.pk}), "Buka perusahaan latihan")
        self.assertTrue(AuditLog.objects.filter(store=store, action="store.practice_opened").exists())
