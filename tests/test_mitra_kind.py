"""Mitra is any partner: the kind is said by a person, shown and filtered, and changes nothing else."""
from django.urls import reverse
from test_sales_docs import Base

from apps.settlements.models import ConsignmentPartner


class MitraKindTests(Base):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.owner)
        self.url = reverse("settlement-partners")

    def add(self, name, kind=None):
        data = {"action": "add_partner", "name": name}
        if kind is not None:
            data["kind"] = kind
        self.client.post(self.url, data)
        return ConsignmentPartner.objects.get(store=self.store, name=name)

    def test_the_kind_is_stored_and_an_unknown_one_stays_empty(self):
        self.assertEqual(self.add("Toko A", "consignment").kind, "consignment")
        self.assertEqual(self.add("Toko B").kind, "")
        self.assertEqual(self.add("Toko C", "bank").kind, "")

    def test_the_list_filters_by_kind(self):
        self.add("Toko Titip", "consignment")
        self.add("Toko Putus", "reseller")
        self.add("Toko Lama")
        page = self.client.get(self.url + "?jenis=consignment")
        self.assertEqual([p.name for p in page.context["partners"]], ["Toko Titip"])
        page = self.client.get(self.url + "?jenis=belum")
        self.assertEqual([p.name for p in page.context["partners"]], ["Toko Lama"])
        self.assertEqual(len(self.client.get(self.url + "?jenis=xx").context["partners"]), 3)

    def test_adding_the_same_name_says_so_and_keeps_the_first(self):
        first = self.add("Toko A", "consignment")
        page = self.client.post(self.url, {"action": "add_partner", "name": "Toko A", "kind": "reseller"}, follow=True)
        self.assertContains(page, "sudah ada")
        first.refresh_from_db()
        self.assertEqual(first.kind, "consignment")

    def test_the_kind_can_be_changed_and_an_edit_without_it_keeps_it(self):
        partner = self.add("Toko A")
        url = reverse("settlement-partner-detail", args=[partner.pk])
        self.assertNotContains(self.client.get(url), "Titip barang")
        self.client.post(url, {"action": "edit_partner", "kind": "consignment", "is_active": "1",
            "payment_term_days": "45 hari"})
        partner.refresh_from_db()
        self.assertEqual((partner.kind, partner.payment_term_days), ("consignment", 45))
        self.assertContains(self.client.get(url), "Titip barang")
        self.client.post(url, {"action": "edit_partner", "is_active": "1"})
        partner.refresh_from_db()
        self.assertEqual((partner.kind, partner.payment_term_days), ("consignment", 45))
