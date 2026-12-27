"""Shop profile (audit M5). Made-up data.

Worked example: a Shopee shop is Non-Star from 1 January and Star from 1 October, and joins "Gratis Ongkir" from
1 March through 30 September. An order of 30 September is Non-Star with the programme; one of 1 October is Star without."""
from datetime import date

from django.contrib.auth.models import User
from django.db import IntegrityError, transaction
from django.test import Client, TestCase
from django.urls import reverse

from apps.channels import shop_profile
from apps.channels.models import SalesChannel, ShopTerm
from apps.channels.shop_profile import ProfileError
from apps.shops.models import AuditLog, Store, StoreStaff
from apps.tax.models import TaxProfile


class ShopProfileTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user("sp-owner")
        self.store = Store.objects.create(owner=self.owner, name="Toko", slug="toko-sp")
        TaxProfile.objects.create(store=self.store, npwp="1111222233334444")
        self.shop = SalesChannel.objects.create(store=self.store, platform="shopee", name="Toko satu")
        self.second = SalesChannel.objects.create(store=self.store, platform="shopee", name="Toko dua")
        self.client = self.login(self.owner)

    def login(self, user):
        client = Client()
        client.force_login(user)
        return client

    def post(self, action, client=None, shop=None, **fields):
        return (client or self.client).post(reverse("merchant-channel-detail", args=[(shop or self.shop).pk]),
            {"action": f"profile_{action}", **fields}, follow=True)

    def test_an_order_is_judged_by_the_profile_of_its_own_day(self):
        self.post("type", name="Star", starts_on="2026-10-01")
        self.post("type", name=" Non-Star ", starts_on="2026-01-01")         # the older one may be typed later
        self.post("program", name="Gratis Ongkir", starts_on="2026-03-01", ends_on="2026-09-30")
        for day, wanted in ((date(2025, 12, 31), (None, [])), (date(2026, 9, 30), ("Non-Star", ["Gratis Ongkir"])),
                (date(2026, 10, 1), ("Star", []))):
            self.assertEqual((shop_profile.seller_type_on(self.shop, day), shop_profile.programs_on(self.shop, day)),
                wanted)
        self.assertIsNone(shop_profile.seller_type_on(self.second, date(2026, 10, 1)))   # each shop its own

    def test_the_same_start_corrects_the_row_and_the_log_keeps_both(self):
        self.post("type", name="Mall", starts_on="2026-01-01")
        self.post("type", name="Star", starts_on="2026-01-01")
        self.assertEqual(ShopTerm.objects.get().name, "Star")
        entry = AuditLog.objects.filter(action="channel.seller_type_set").latest("pk")
        self.assertEqual((entry.details["before"], entry.details["name"]), ("Mall", "Star"))
        with self.assertRaises(IntegrityError), transaction.atomic():
            ShopTerm.objects.create(channel=self.shop, kind="seller_type", name="X", starts_on=date(2026, 1, 1))

    def test_a_programme_is_never_joined_twice_at_once(self):
        shop_profile.add_program(self.shop, "Cashback", "2026-01-01")
        with self.assertRaisesMessage(ProfileError, "masih berjalan"):
            shop_profile.add_program(self.shop, "cashback", "2026-06-01")
        term = ShopTerm.objects.get()
        with self.assertRaisesMessage(ProfileError, "sebelum tanggal mulainya"):
            shop_profile.end_program(self.shop, term.pk, "2025-12-31")
        self.post("end", term=term.pk, ends_on="2026-05-31")
        shop_profile.add_program(self.shop, "Cashback", "2026-06-01")        # joined again the next day
        self.assertEqual(shop_profile.programs_on(self.shop, date(2026, 5, 31)), ["Cashback"])
        with self.assertRaisesMessage(ProfileError, "sudah tercatat"):       # the first may not grow into the second
            shop_profile.end_program(self.shop, term.pk, "2026-06-01")
        self.post("remove", term=term.pk)
        self.assertEqual(ShopTerm.objects.count(), 1)
        self.assertTrue(AuditLog.objects.filter(action="channel.profile_row_removed").exists())

    def test_the_tax_id_is_the_companys_unless_the_shop_has_its_own(self):
        self.assertEqual(shop_profile.tax_id_of(self.shop), "1111222233334444")
        self.post("tax", tax_id="5555 6666 7777 8888")
        self.shop.refresh_from_db()
        self.assertEqual(shop_profile.tax_id_of(self.shop), "5555666677778888")
        self.assertEqual(shop_profile.tax_id_of(self.second), "1111222233334444")
        page = self.client.get(reverse("merchant-channel-detail", args=[self.shop.pk]))
        self.assertContains(page, "•••• 8888")
        self.assertNotContains(page, "5555666677778888")
        self.assertNotIn("5555666677778888", str(list(AuditLog.objects.values_list("details", flat=True))))
        for wrong in ("123", "abc"):
            self.assertContains(self.post("tax", tax_id=wrong), "harus 16 angka")
        self.post("tax", tax_id="1111222233334444")
        self.shop.refresh_from_db()
        self.assertEqual(self.shop.tax_id, "")

    def test_typed_mistakes_come_back_as_messages(self):
        for action, fields, words in (("type", {"name": "", "starts_on": "2026-01-01"}, "Isi jenis toko"),
                ("type", {"name": "Star", "starts_on": "2026-13-45"}, "tidak terbaca"),
                ("program", {"name": "A", "starts_on": ""}, "Isi tanggal mulai program"),
                ("program", {"name": "x" * 81, "starts_on": "2026-01-01"}, "terlalu panjang"),
                ("end", {"term": "abc", "ends_on": "2026-01-01"}, "sudah tidak ada"),
                ("apa", {}, "tidak dikenal")):
            self.assertContains(self.post(action, **fields), words)
        self.assertFalse(ShopTerm.objects.exists())

    def test_only_this_company_and_the_right_role(self):
        term = shop_profile.add_program(self.shop, "Cashback", "2026-01-01")
        stranger = User.objects.create_user("sp-stranger")
        Store.objects.create(owner=stranger, name="Lain", slug="lain-sp")
        self.assertEqual(self.post("remove", self.login(stranger), term=term.pk).status_code, 404)
        self.post("remove", shop=self.second, term=term.pk)                  # another shop's row by its id
        viewer = User.objects.create_user("sp-viewer")
        StoreStaff.objects.create(store=self.store, user=viewer, role="viewer")
        client = self.login(viewer)
        self.assertIn(self.post("remove", client, term=term.pk).status_code, (403, 404))
        self.assertTrue(ShopTerm.objects.filter(pk=term.pk).exists())
        page = client.get(reverse("merchant-channel-detail", args=[self.shop.pk]))
        self.assertContains(page, "Cashback")
        self.assertNotContains(page, "profile_remove")

    def test_the_lists_show_it_and_ask_for_it(self):
        month = reverse("merchant-marketplace-month")
        self.assertContains(self.client.get(month), "isi jenis toko", count=2)
        shop_profile.set_seller_type(self.shop, "Star", "2026-01-01")
        self.assertContains(self.client.get(month), "isi jenis toko", count=1)
        self.assertContains(self.client.get(reverse("merchant-channels")), "Toko satu · Star")
