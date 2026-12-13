"""Menu pribadi: the owner picks which menus one staff member sees.

Worked example: Devan (owner) adds Joko as Warehouse and ticks only Stok gudang and Penerimaan barang. Joko's sidebar
shows those two and no Beranda; /books/ sends him to the first of them; Produk and Stok opname (in his role) answer 403;
a receipt page under Penerimaan barang opens; the search lists no invoice; the small JSON helper a form calls still
answers. "Semua menu perannya" gives him his whole role back. The owner and one's own account cannot be limited, and
a menu outside the role is refused.
"""
from django.contrib.auth.models import User
from django.urls import reverse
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
        self.assertNotEqual(self.client.get(reverse("merchant-sku-check") + "?sku=X").status_code, 403)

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

    def test_the_staff_page_shows_the_dialog(self):
        self.limit([STOCK, RECEIPTS])
        page = self.client.get(reverse("merchant-staff"))
        self.assertContains(page, "Atur menu")
        self.assertContains(page, "2 menu")
        self.assertContains(page, f'value="{STOCK}" checked')
        self.assertContains(page, '<a href="/books/" class="nav-home')     # the owner keeps Beranda
