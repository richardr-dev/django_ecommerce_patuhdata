"""Kasir per outlet (2026-12-18, user: "each company have their own cashier and each outlet have their own cashier as
well"). The owner adds a cashier on the Kasir (POS) page or on Staf & akses; the cashier is pinned to that outlet,
signs in at /kasir/ and opens only that outlet's registers."""
from django.contrib.auth import get_user_model
from django.urls import reverse
from test_pos import PosBase

from apps.catalog.models import Warehouse
from apps.pos import cashiers
from apps.pos import services as pos
from apps.shops.models import AuditLog, StoreStaff

User = get_user_model()


class CashierPerOutletTests(PosBase):
    def setUp(self):
        super().setUp()
        self.bandung = Warehouse.objects.create(store=self.store, code="BDG", name="Outlet Bandung", is_outlet=True,
            priority=300)
        self.b1 = pos.create_register(self.store, outlet=self.bandung, code="B1", actor=self.owner)
        self.client.force_login(self.owner)

    def test_the_owner_adds_a_cashier_to_an_outlet_who_then_sees_only_its_registers(self):
        response = self.client.post(reverse("merchant-pos-cashier-new"), {"name": "Sari", "contact": "081234567801",
            "outlet": self.bandung.pk, "password": "kasir-bandung-1"})
        self.assertRedirects(response, reverse("merchant-pos") + "#kasir", fetch_redirect_response=False)
        member = StoreStaff.objects.get(store=self.store, user__first_name="Sari")
        self.assertEqual((member.role, member.outlet, member.sites.count()), ("cashier", self.bandung, 0))
        self.assertEqual([r.code for r in pos.registers_for(self.store, member.user)], ["B1"])
        self.assertTrue(AuditLog.objects.filter(store=self.store, action="staff.invited",
            details__outlet="Outlet Bandung").exists())
        cashier = self.client_class()
        self.assertTrue(cashier.login(username=member.user.username, password="kasir-bandung-1"))
        home = cashier.get(reverse("pos-app"))
        self.assertContains(home, "B1")
        self.assertNotContains(home, "Outlet Kemang")
        self.assertEqual(cashier.get(reverse("merchant-pos-sell", args=[self.register.pk])).status_code, 404)

    def test_the_pos_page_lists_cashiers_per_outlet_for_the_owner_only(self):
        page = self.client.get(reverse("merchant-pos"))
        self.assertContains(page, "Kasir per outlet")
        self.assertContains(page, "/kasir/")
        rows, loose = cashiers.by_outlet(self.store)
        self.assertEqual([(r["outlet"].name, [m.user.username for m in r["cashiers"]]) for r in rows],
            [("Outlet Kemang", ["kasir"]), ("Outlet Bandung", [])])
        self.assertEqual(loose, [])
        manager = User.objects.create_user("manajer", password="x")
        StoreStaff.objects.create(store=self.store, user=manager, role="manager")
        self.client.force_login(manager)
        page = self.client.get(reverse("merchant-pos"))
        self.assertEqual(page.status_code, 200)
        self.assertNotContains(page, "Kasir per outlet")
        self.assertEqual(self.client.post(reverse("merchant-pos-cashier-new"), {"name": "X", "contact": "0812345678",
            "outlet": self.bandung.pk}).status_code, 404)

    def test_without_a_password_the_page_shows_the_invite_link_and_it_lands_in_the_kasir(self):
        self.client.post(reverse("merchant-pos-cashier-new"), {"name": "Budi", "contact": "budi@kasir.test",
            "outlet": self.outlet.pk})
        page = self.client.get(reverse("merchant-pos"))
        self.assertContains(page, "Kirim link ke Budi")
        link = page.context["cashier_invite"]["link"]
        user = User.objects.get(username="budi@kasir.test")
        self.assertFalse(user.has_usable_password())
        stranger = self.client_class()
        path = link.split("://", 1)[1].split("/", 1)[1]
        response = stranger.post("/" + path, {"new_password1": "Kasir-baru-2026", "new_password2": "Kasir-baru-2026"})
        self.assertRedirects(response, reverse("pos-app"), fetch_redirect_response=False)

    def test_refusals(self):
        with self.assertRaises(cashiers.CashierError):                  # an outlet is required
            cashiers.add_cashier(self.store, name="A", contact="0812345678", outlet=None, actor=self.owner)
        with self.assertRaises(cashiers.CashierError):                  # a plain warehouse is not an outlet
            cashiers.add_cashier(self.store, name="A", contact="0812345678", outlet=self.gudang.pk, actor=self.owner)
        manager = User.objects.create_user("mgr@x.test", email="mgr@x.test", password="x")
        StoreStaff.objects.create(store=self.store, user=manager, role="manager")
        with self.assertRaises(cashiers.CashierError) as caught:        # already staff in another role
            cashiers.add_cashier(self.store, name="M", contact="mgr@x.test", outlet=self.outlet.pk, actor=self.owner)
        self.assertIn("Ubah perannya", str(caught.exception))
        with self.assertRaises(cashiers.CashierError):                  # weak password
            cashiers.add_cashier(self.store, name="W", contact="0812345699", outlet=self.outlet.pk, password="123",
                actor=self.owner)
        self.assertFalse(User.objects.filter(username="0812345699").exists())

    def test_the_staff_page_asks_the_outlet_for_a_cashier_and_moves_it(self):
        response = self.client.post(reverse("merchant-staff"), {"name": "Rina", "contact": "081298765432",
            "role": "cashier", "password": ""})
        self.assertEqual(response.status_code, 200)                     # two outlets: it must be chosen
        self.assertContains(response, "Pilih outlet")
        self.assertFalse(StoreStaff.objects.filter(store=self.store, user__first_name="Rina").exists())
        self.client.post(reverse("merchant-staff"), {"name": "Rina", "contact": "081298765432", "role": "cashier",
            "password": "Rina-kasir-2026", "outlet": self.outlet.pk})
        member = StoreStaff.objects.get(store=self.store, user__first_name="Rina")
        self.assertEqual(member.outlet, self.outlet)
        page = self.client.get(reverse("merchant-staff"))
        self.assertContains(page, "Kasir · Outlet Kemang")
        response = self.client.post(reverse("merchant-staff-update", args=[member.pk]), {"action": "outlet",
            "outlet": self.bandung.pk, "next": "pos"})
        self.assertRedirects(response, reverse("merchant-pos") + "#kasir", fetch_redirect_response=False)
        member.refresh_from_db()
        self.assertEqual(member.outlet, self.bandung)
        self.assertEqual([r.code for r in pos.registers_for(self.store, member.user)], ["B1"])

    def test_a_role_change_pins_or_releases_the_outlet(self):
        member = StoreStaff.objects.get(user=self.kasir)
        self.client.post(reverse("merchant-staff-update", args=[member.pk]), {"role": "warehouse"})
        member.refresh_from_db()
        self.assertEqual((member.role, member.outlet), ("warehouse", None))
        self.bandung.is_active = False
        self.bandung.save(update_fields=["is_active"])
        self.client.post(reverse("merchant-staff-update", args=[member.pk]), {"role": "cashier"})
        member.refresh_from_db()
        self.assertEqual((member.role, member.outlet), ("cashier", self.outlet))   # the only outlet left
