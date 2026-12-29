"""Menu ringkas: the sidebar starts short (everyday pages), "Menu lengkap" shows everything, the page you are on
is never hidden, and every page stays in the menu search."""
import re

from django.contrib.auth.models import User
from django.test import Client, TestCase
from django.urls import reverse

from apps.orders.templatetags.merchant_nav import CORE, NAV
from apps.shops.models import Store, StoreStaff


def nav_html(page):
    html = page.content.decode()
    return html.split('id="pd-nav"')[1].split("</nav>")[0]


def visible_labels(nav):
    """Links a person sees in the short menu: those not marked nav-extra."""
    return [label.strip() for cls, label in re.findall(r'class="(nav-link[^"]*)"[^>]*>\s*<span>([^<]+)</span>', nav)
            if "nav-extra" not in cls]


class SimpleMenuTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user("nav-owner")
        self.store = Store.objects.create(owner=self.owner, name="Toko", slug="toko-nav")
        self.client = Client()
        self.client.force_login(self.owner)

    def test_every_core_label_names_a_real_link(self):
        labels = {(group.label, link.label) for _title, groups in NAV for group in groups for link in group.links}
        for group, names in CORE.items():
            for name in names:
                self.assertIn((group, name), labels, f"{group} › {name}")

    def test_the_short_menu_shows_everyday_pages_and_keeps_the_rest_in_the_page(self):
        nav = nav_html(self.client.get(reverse("merchant-dashboard")))
        shown = visible_labels(nav)
        self.assertIn("Invoice penjualan", shown)
        self.assertIn("Impor &amp; rekonsiliasi", shown)
        self.assertNotIn("Impor pesanan", shown)                  # a tab of that page, still in the menu search
        self.assertIn("Impor pesanan", nav)
        self.assertNotIn("Jurnal penyesuaian", shown)
        self.assertIn("Jurnal penyesuaian", nav)                  # still there for the menu search
        self.assertLess(len(shown), 44)   # Riwayat + Posisi stok (12-08), Analisis x3 (12-11), Tutup bulan (12-23)
        self.assertIn('data-default="simple"', nav)
        self.assertIn("Tampilkan menu lengkap", nav)

    def test_the_page_you_are_on_is_never_hidden(self):
        nav = nav_html(self.client.get(reverse("merchant-adjustments")))
        self.assertIn("Jurnal penyesuaian", visible_labels(nav))
        group = re.search(r'<details class="nav-group([^"]*)" name="pd-nav" open>\s*<summary>.*?Buku besar', nav, re.DOTALL)
        self.assertIsNotNone(group)
        self.assertNotIn("nav-extra", group.group(1))

    def test_an_accountant_starts_on_the_full_menu(self):
        person = User.objects.create_user("nav-acc")
        StoreStaff.objects.create(store=self.store, user=person, role="accountant")
        self.client.force_login(person)
        self.assertIn('data-default="full"', nav_html(self.client.get(reverse("merchant-dashboard"))))


class ClusterTests(TestCase):
    def test_a_line_moves_to_the_first_page_of_the_cluster_a_person_may_open(self):
        from unittest import mock

        from apps.orders import nav_access
        owner = User.objects.create_user("nav-gap")
        store = Store.objects.create(owner=owner, name="Toko", slug="toko-gap")
        staff = User.objects.create_user("nav-gap-ops")
        StoreStaff.objects.create(store=store, user=staff, role="ops")
        self.client.force_login(staff)
        refused = {**nav_access.REFUSED, "ops": nav_access.REFUSED.get("ops", frozenset()) | {"merchant-quotes"}}
        with mock.patch.object(nav_access, "REFUSED", refused):
            nav = nav_html(self.client.get(reverse("merchant-sales-invoices")))
        lined = re.findall(r'class="nav-link[^"]*nav-gap"[^>]*>\s*<span>([^<]+)</span>', nav)
        self.assertNotIn("Penawaran", nav)
        self.assertIn("Pesanan penjualan", lined)
        self.assertNotIn("Surat jalan", lined)


class NavLookTests(TestCase):
    def test_every_group_has_its_own_icon_in_one_colour(self):
        from pathlib import Path

        from apps.orders.templatetags.icons import ICONS
        from apps.orders.templatetags.merchant_nav import NAV
        icons = [group.icon for _, groups in NAV for group in groups if group.label != "Toko online"]
        self.assertEqual(len(icons), len(set(icons)))
        css = Path("static/css/merchant-shell.css").read_text()
        for name in icons:
            self.assertIn(name, ICONS)
        self.assertNotIn("data-tone", css)          # one colour for all: shape and name tell them apart

    def test_one_group_is_open_at_a_time(self):
        owner = User.objects.create_user("nav-one")
        Store.objects.create(owner=owner, name="Toko", slug="toko-one")
        self.client.force_login(owner)
        nav = nav_html(self.client.get(reverse("merchant-sales-invoices")))
        groups = re.findall(r"<details[^>]*>", nav)
        self.assertGreater(len(groups), 8)
        self.assertTrue(all('name="pd-nav"' in group for group in groups))
        self.assertEqual(sum(" open" in group for group in groups), 1)
