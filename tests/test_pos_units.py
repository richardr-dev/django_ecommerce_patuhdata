"""Dus at the kasir: the screen turns a carton into its pcs; the server only ever counts pcs."""
from decimal import Decimal

from django.urls import reverse
from test_pos import PosBase

from apps.catalog.units import save_unit
from apps.pos import services as pos


class CartonTests(PosBase):
    def test_the_register_knows_the_carton_and_its_barcode(self):
        save_unit(self.kabel, name="dus", factor=12, barcode="8991234567890")
        entry = next(item for item in pos.catalog(self.store, self.outlet) if item["id"] == self.kabel.pk)
        self.assertEqual((entry["base"], entry["units"]), ("pcs", [["dus", 12, "8991234567890"]]))

    def test_a_carton_taken_out_of_use_is_not_offered(self):
        unit = save_unit(self.kabel, name="dus", factor=12)
        unit.is_active = False
        unit.save()
        entry = next(item for item in pos.catalog(self.store, self.outlet) if item["id"] == self.kabel.pk)
        self.assertEqual(entry["units"], [])

    def test_one_carton_leaves_the_shelf_as_twelve(self):
        self.open()
        sale = pos.sell(self.register, cashier=self.kasir, lines=[{"product": self.kabel, "qty": 12}],
            tenders=[{"method": "cash", "amount": 1_200_000}])
        self.assertEqual((sale.total, self.shelf(self.outlet, self.kabel)), (Decimal(1_200_000), 8))

    def test_the_screen_can_hold_a_cart(self):
        self.open()
        self.client.force_login(self.kasir)
        page = self.client.get(reverse("merchant-pos-sell", args=[self.register.pk]))
        self.assertContains(page, 'id="hold-open"')
        self.assertContains(page, "Keranjang ditahan")
