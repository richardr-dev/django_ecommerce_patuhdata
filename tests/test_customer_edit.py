"""One customer seen and changed on its own page, and where every customer came from."""
from django.contrib.auth.models import User
from django.test import Client, TestCase

from apps.channels.models import ChannelBuyer
from apps.shops import customer_source
from apps.shops.models import AuditLog, Customer, Store, StoreStaff
from apps.shops.segments import customers_in


class CustomerEditTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user("pemilik", password="x")
        self.store = Store.objects.create(owner=self.owner, name="Maju", slug="maju")
        self.client.force_login(self.owner)
        self.budi = Customer.objects.create(store=self.store, name="Budi", phone="0812-1111-2222", customer_code="C-1",
            address="Bandung", source="import", source_note="daftar.xlsx")
        self.url = f"/books/customers/{self.budi.pk}/ubah/"

    def save(self, client=None, fetch=True, **data):
        headers = {"X-Requested-With": "fetch"} if fetch else {}
        return (client or self.client).post(self.url, {"name": "Budi", "phone": "0812-1111-2222", "customer_code": "C-1",
            "address": "Bandung", **data}, headers=headers)

    def test_every_detail_is_saved_and_the_log_names_the_fields_only(self):
        reply = self.save(name="Budi Santoso", email="b@x.com", company_name="CV Budi", address="Cimahi",
            accepts_marketing="1")
        self.assertIn("url", reply.json())
        self.budi.refresh_from_db()
        self.assertEqual((self.budi.name, self.budi.email, self.budi.company_name, self.budi.address,
            self.budi.accepts_marketing, self.budi.source), ("Budi Santoso", "b@x.com", "CV Budi", "Cimahi", True, "import"))
        details = str(AuditLog.objects.get(action="customer.updated").details)
        self.assertIn("Alamat", details)
        self.assertNotIn("Bandung", details)

    def test_wrong_details_are_refused_with_the_reason(self):
        Customer.objects.create(store=self.store, name="Sari", phone="081299998888", customer_code="C-2")
        for data, why in (({"name": " "}, "wajib"), ({"email": "x@"}, "Email"), ({"npwp": "12"}, "NPWP"),
                ({"phone": "+62 812 9999 8888"}, "Sari"), ({"customer_code": "C-2"}, "Sari")):
            reply = self.save(**data)
            self.assertEqual(reply.status_code, 400, data)
            self.assertIn(why, reply.json()["error"])
        self.assertRedirects(self.save(fetch=False, name=""), f"/books/customers/{self.budi.pk}/")
        self.budi.refresh_from_db()
        self.assertEqual((self.budi.name, self.budi.phone), ("Budi", "0812-1111-2222"))

    def test_a_viewer_and_another_company_cannot(self):
        viewer = User.objects.create_user("lihat", password="x")
        StoreStaff.objects.create(store=self.store, user=viewer, role="viewer")
        stranger = User.objects.create_user("lain", password="x")
        Store.objects.create(owner=stranger, name="Lain", slug="lain")
        for user in (viewer, stranger):
            client = Client()
            client.force_login(user)
            self.assertEqual(self.save(client=client, name="X").status_code, 404)
        client = Client()
        client.force_login(viewer)
        self.assertNotContains(client.get("/books/customers/"), "buka=customer-edit")
        page = client.get(f"/books/customers/{self.budi.pk}/")
        self.assertNotContains(page, 'id="customer-edit"')
        self.assertNotContains(page, "0812-1111-2222")

    def test_the_card_and_the_list_show_the_source(self):
        page = self.client.get(f"/books/customers/{self.budi.pk}/")
        self.assertContains(page, "Impor pelanggan · daftar.xlsx")
        self.assertContains(page, 'id="customer-edit"')
        self.assertContains(self.client.get("/books/customers/"), "daftar.xlsx")

    def test_the_source_filter_agrees_with_the_label(self):
        buyer = ChannelBuyer.objects.create(store=self.store, platform="shopee", external_id="u1", name="U")
        Customer.objects.create(store=self.store, name="Lama impor", customer_code="PLG-00007")
        Customer.objects.create(store=self.store, name="Lama Shopee", channel_buyer=buyer)
        Customer.objects.create(store=self.store, name="Lama")
        Customer.objects.create(store=self.store, name="Kasir", source="pos")
        everyone = list(Customer.objects.filter(store=self.store).select_related("channel_buyer"))
        for code, _label in customer_source.CHOICES:
            self.assertEqual({c.name for c in customers_in(self.store, {"sumber": code})},
                {c.name for c in everyone if customer_source.source_of(c) == code}, code)
        self.assertNotContains(self.client.get("/books/customers/?sumber=pos"), "daftar.xlsx")
        self.assertEqual(self.client.get("/books/customers/export/?sumber=pos").status_code, 200)

    def test_a_buyer_waiting_for_approval_can_be_opened(self):
        waiting = Customer.objects.create(store=self.store, name="Pembeli baru", status="pending")
        self.assertContains(self.client.get("/books/customers/"), f'href="/books/customers/{waiting.pk}/"')
        self.assertEqual(self.client.get(f"/books/customers/{waiting.pk}/").status_code, 200)

    def test_added_by_hand_says_so(self):
        self.client.post("/books/customers/new/", {"name": "Ani"})
        self.assertEqual(Customer.objects.get(name="Ani").source, "manual")
