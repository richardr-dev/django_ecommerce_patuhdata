"""The generic back-office pages (Kategori, Gudang & outlet, Pengiriman, Promosi…): Indonesian wording, and what is
typed on them is saved as before."""
from datetime import timedelta
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone
from django.utils.html import escape

from apps.catalog.models import Warehouse
from apps.orders.models import Coupon, ShippingMethod
from apps.orders.views import BACKOFFICE
from apps.shops.models import Store

ENGLISH = ("Flat rate", "Free above", "Is active", "Starts at", "Stock limit", "Button label", "Image", "Position",
    "Show in header", "Is published", "Back office", "Optional maximum")


class SetupPageTests(TestCase):
    def setUp(self):
        owner = User.objects.create_user("setup-owner")
        self.store = Store.objects.create(owner=owner, name="Toko", slug="toko-setup")
        self.place = Warehouse.objects.create(store=self.store, code="MAIN", name="Gudang Utama")
        self.client = Client()
        self.client.force_login(owner)

    def test_no_page_shows_english_field_names(self):
        for section, (_, form_class, title, _) in BACKOFFICE.items():
            if section == "products":
                continue
            self.assertContains(self.client.get(reverse("merchant-entity-list", args=[section])), escape(title))
            if form_class is None or section == "reviews":
                continue
            page = self.client.get(reverse("merchant-entity-new", args=[section]))
            labels = [str(f.label) for f in page.context["form"].visible_fields()]
            helps = " ".join(str(f.help_text) for f in page.context["form"].visible_fields())
            for word in ENGLISH:
                self.assertNotIn(word, labels, section)
                self.assertNotIn(word, helps, section)

    def test_a_shipping_method_opens_and_saves_unchanged(self):
        method = ShippingMethod.objects.create(store=self.store, code="reguler", name="Reguler", flat_rate=18000,
            free_above=250000, eta="2-3 hari")
        url = reverse("merchant-entity-edit", args=["shipping", method.pk])
        form = self.client.get(url).context["form"]
        data = {f.name: "" if f.value() is None else f.value() for f in form}
        self.assertRedirects(self.client.post(url, data), reverse("merchant-entity-list", args=["shipping"]))
        method.refresh_from_db()
        self.assertEqual((method.flat_rate, method.free_above, method.is_active), (Decimal(18000), Decimal(250000), True))

    def test_a_voucher_keeps_its_start_and_end(self):
        start = timezone.localtime().replace(second=0, microsecond=0)
        end = start + timedelta(days=3)
        url = reverse("merchant-entity-new", args=["coupons"])
        self.assertContains(self.client.get(url), 'type="datetime-local"')
        self.client.post(url, {"code": "HEMAT", "kind": Coupon._meta.get_field("kind").choices[0][0], "value": "10000",
            "minimum_spend": "0", "per_customer_limit": "", "usage_limit": "", "is_active": "on",
            "starts_at": f"{start:%Y-%m-%dT%H:%M}", "ends_at": f"{end:%Y-%m-%dT%H:%M}"})
        voucher = Coupon.objects.get(store=self.store, code="HEMAT")
        self.assertEqual((voucher.starts_at, voucher.ends_at), (start, end))
        page = self.client.get(reverse("merchant-entity-edit", args=["coupons", voucher.pk]))
        self.assertContains(page, f'value="{start:%Y-%m-%dT%H:%M}"')

    def test_yes_no_columns_are_not_a_status_and_a_refused_form_names_the_field(self):
        page = self.client.get(reverse("merchant-entity-list", args=["warehouses"]))
        self.assertContains(page, "Tidak")                         # not an outlet, which is no "Nonaktif"
        self.assertNotContains(page, "Nonaktif")
        page = self.client.post(reverse("merchant-entity-new", args=["warehouses"]), {"name": "", "code": "MAIN"})
        self.assertContains(page, "Belum disimpan")
        self.assertEqual(Warehouse.objects.filter(store=self.store).count(), 1)
