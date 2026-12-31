"""Menu pribadi: the owner picks which menus one staff member sees.

Worked example: Devan (owner) adds Joko as Warehouse and ticks only Stok gudang and Penerimaan barang. Joko's sidebar
shows those two and no Beranda; /books/ sends him to the first of them; Produk and Stok opname (in his role) answer 403;
a receipt page under Penerimaan barang opens; the search lists no invoice; the small JSON helper a form calls still
answers. "Semua menu perannya" gives him his whole role back. The owner and one's own account cannot be limited, and
a menu outside the role is refused.
"""
import re

from django.contrib.auth.models import User
from django.urls import get_resolver, reverse
from test_sales_docs import Base

from apps.shops import staff_menus
from apps.shops.models import AuditLog, StoreStaff
from apps.tax.sales import create_sales_invoice

STOCK, RECEIPTS = "merchant-stock", "merchant-goods-receipts"


class StaffMenuTests(Base):
    def setUp(self):
        super().setUp()
        self.joko = User.objects.create_user("joko", password="x")
        self.member = StoreStaff.objects.create(store=self.store, user=self.joko, role="warehouse")

    def limit(self, keys):
        self.client.force_login(self.owner)
        return self.client.post(reverse("merchant-staff-update", args=[self.member.id]),
            {"action": "menu", "menu": keys})

    def test_the_owner_ticks_two_menus_and_the_rest_is_closed(self):
        choices = {key for group in staff_menus.choices(self.store, "warehouse") for key, _l in group["links"]}
        self.assertIn(STOCK, choices)
        self.assertNotIn("merchant-trial-balance", choices)        # never wider than the role
        self.assertRedirects(self.limit([STOCK, RECEIPTS]), reverse("merchant-staff"), fetch_redirect_response=False)
        self.member.refresh_from_db()
        self.assertEqual(set(self.member.menu), {STOCK, RECEIPTS})
        self.assertTrue(AuditLog.objects.filter(store=self.store, action="staff.menu_changed").exists())

        self.client.force_login(self.joko)
        self.assertRedirects(self.client.get(reverse("merchant-dashboard")), reverse(RECEIPTS),
            fetch_redirect_response=False)      # the first of his menus in sidebar order
        page = self.client.get(reverse(STOCK))
        self.assertEqual(page.status_code, 200)
        html = page.content.decode()
        self.assertIn(reverse(RECEIPTS), html)
        self.assertNotIn('<a href="/books/" class="nav-home', html)
        self.assertNotIn(reverse("merchant-stock-counts"), html)
        self.assertEqual(self.client.get(reverse(RECEIPTS)).status_code, 200)
        for name in ("merchant-stock-counts", "merchant-sales-invoices"):
            page = self.client.get(reverse(name))
            self.assertEqual(page.status_code, 403, name)
            self.assertContains(page, "tidak dibuka untuk Anda", status_code=403)
        products = self.client.get("/books/setup/products/")
        self.assertEqual(products.status_code, 403)
        # a helper a form calls is not a menu
        self.assertNotEqual(self.client.get(reverse("merchant-search") + "?q=X").status_code, 403)

    def test_search_lists_only_what_opens(self):
        invoice = create_sales_invoice(self.store, buyer_name="Toko Cari", on_credit=True,
            lines=[{"product": self.kabel, "qty": 1, "unit_price": 1000}])
        self.client.force_login(self.owner)
        self.assertContains(self.client.get(reverse("merchant-search") + "?q=Toko Cari"), invoice.number)
        self.member.role = "admin"
        self.member.save()
        self.limit([STOCK])
        self.client.force_login(self.joko)
        self.assertNotContains(self.client.get(reverse("merchant-search") + "?q=Toko Cari"), invoice.number)

    def test_all_menus_back_and_who_cannot_be_limited(self):
        self.limit([STOCK])
        self.client.post(reverse("merchant-staff-update", args=[self.member.id]), {"action": "menu", "all": "1"})
        self.member.refresh_from_db()
        self.assertEqual(self.member.menu, [])
        self.assertIsNone(staff_menus.allowed(self.joko, self.store))
        # ticking everything is the same as no limit
        every = [key for group in staff_menus.choices(self.store, "warehouse") for key, _l in group["links"]]
        self.limit(every)
        self.member.refresh_from_db()
        self.assertEqual(self.member.menu, [])
        with self.assertRaises(staff_menus.MenuError):
            staff_menus.set_menu(self.store, self.member, ["merchant-trial-balance"], actor=self.owner)
        with self.assertRaises(staff_menus.MenuError):
            staff_menus.set_menu(self.store, self.member, [STOCK], actor=self.joko)
        self.assertIsNone(staff_menus.allowed(self.owner, self.store))

    def test_the_person_page_sets_and_shows_the_pages(self):
        here = reverse("merchant-staff-update", args=[self.member.id])
        self.client.force_login(self.owner)
        self.assertRedirects(self.client.post(here, {"action": "menu", "all": "", "menu": [STOCK, RECEIPTS],
            "next": "person"}), here)
        page = self.client.get(here)
        self.assertContains(page, f'value="{STOCK}" checked')
        self.assertContains(page, 'value="merchant-stock-counts">')
        self.client.post(here, {"action": "menu", "all": "", "next": "person"})             # nothing ticked: refused
        self.member.refresh_from_db()
        self.assertEqual(len(self.member.menu), 2)
        self.client.force_login(self.joko)
        self.assertEqual(self.client.get(here).status_code, 403)

    def test_an_admin_with_chosen_pages_cannot_widen_their_own_access(self):
        self.member.role = "admin"
        self.member.save()
        every = [key for group in staff_menus.choices(self.store, "admin") for key, _l in group["links"]]
        self.limit([key for key in every if key != "merchant-access"])      # Staf & akses ticked by hand: left out
        self.member.refresh_from_db()
        self.assertNotIn("merchant-staff", self.member.menu)
        self.client.force_login(self.joko)
        friend = {"name": "Teman", "contact": "teman@example.com", "role": "admin"}
        for answer in (self.client.get(reverse("merchant-staff")), self.client.get(reverse("merchant-access")),
                self.client.post(reverse("merchant-staff"), friend)):
            self.assertEqual(answer.status_code, 403)
        self.assertFalse(User.objects.filter(username="teman@example.com").exists())
        self.member.menu = ["merchant-staff", STOCK]                        # chosen before this rule existed
        self.member.save()
        self.client.force_login(self.joko)
        self.assertEqual(self.client.get(reverse("merchant-staff")).status_code, 404)

    def test_downloads_and_loose_pages_follow_their_menu(self):
        invoice = create_sales_invoice(self.store, buyer_name="Toko Cari", on_credit=True,
            lines=[{"product": self.kabel, "qty": 1, "unit_price": 1000}])
        self.member.role = "admin"
        self.member.save()
        self.limit([STOCK])
        self.client.force_login(self.joko)
        for path in (reverse("merchant-orders-csv"), reverse("merchant-subscribers-csv"),
                reverse("merchant-invoice", args=[invoice.pk]), reverse("merchant-entity-list", args=["subscribers"])):
            self.assertEqual(self.client.get(path).status_code, 403, path)
        self.assertEqual(self.client.post(reverse("merchant-store-toggle")).status_code, 403)
        self.limit(["merchant-orders"])
        self.client.force_login(self.joko)
        self.assertEqual(self.client.get(reverse("merchant-orders-csv")).status_code, 200)

    def test_every_address_is_under_a_menu_or_on_the_known_list(self):
        """A new page no sidebar link claims is open to a limited person: it must be put here on purpose."""
        known = {"merchant-account-security", "merchant-profile", "merchant-help", "merchant-logout", "merchant-search",
            "merchant-start-guide", "merchant-setup-widget", "merchant-quick-defaults", "staff-invite-accept"}
        def walk(patterns, before=""):
            for item in patterns:
                path = before + str(item.pattern)
                if hasattr(item, "url_patterns"):
                    yield from walk(item.url_patterns, path)
                elif path.startswith("books/") and not path.startswith("books/api/"):
                    yield path, item.name
        loose = set()
        for pattern, name in walk(get_resolver().url_patterns):
            path = "/" + re.sub(r"<(\w+:)?\w+>", lambda m: "1" if m.group(1) == "int:" else "x", pattern)
            if staff_menus.page_open(frozenset(), path, name):
                loose.add(name)
        self.assertEqual(loose - known, set())

    def test_a_new_role_keeps_only_the_pages_it_has(self):
        self.member.role = "admin"
        self.member.save()
        self.limit([STOCK, "merchant-trial-balance"])
        here = reverse("merchant-staff-update", args=[self.member.id])
        self.client.post(here, {"role": "warehouse", "next": "person"})
        self.member.refresh_from_db()
        self.assertEqual(self.member.menu, [STOCK])

    def test_the_staff_page_links_to_the_person(self):
        self.limit([STOCK, RECEIPTS])
        page = self.client.get(reverse("merchant-staff"))
        self.assertContains(page, "Atur akses")
        self.assertContains(page, "2 halaman")
        self.assertContains(page, '<a href="/books/" class="nav-home')     # the owner keeps Beranda
