"""The buyer at the register (``pos.find_customers`` / ``pos.customer_for``).

Worked example: Ibu Sari buys a Kabel and gives 0812-3456-7890. She becomes a customer, the receipt and its invoice
carry her, and WhatsApp opens with her e-receipt. Next week +62 812 3456 7890 is the same Ibu Sari, not a second one."""
import json
from urllib.parse import unquote

from django.test import Client
from django.urls import reverse
from test_pos import PosBase

from apps.catalog.models import PriceList, PriceListItem, Product, ProductVariant
from apps.pos import services as pos
from apps.pos.models import PosSale
from apps.shops.models import AuditLog, Customer, Store
from apps.tax.pricing import list_price, list_prices


class BuyerTests(PosBase):
    def setUp(self):
        super().setUp()
        self.open()
        self.before = set(Customer.objects.values_list("pk", flat=True))   # the shared setup has some
        self.web = Client()
        self.web.force_login(self.kasir)

    def ring(self, idem="a", **buyer):
        body = {"idem": idem, "discount": 0, "tenders": [{"method": "cash", "amount": 100_000}],
            "lines": [{"id": self.kabel.pk, "qty": 1, "discount": 0}], **buyer}
        return self.web.post(reverse("merchant-pos-sell", args=[self.register.pk]), json.dumps(body),
            content_type="application/json")

    def new(self):
        return list(Customer.objects.exclude(pk__in=self.before))

    def find(self, text):
        return self.web.get(reverse("merchant-pos-customers", args=[self.register.pk]), {"q": text}).json()["customers"]

    def test_a_number_makes_one_customer_whatever_its_spelling(self):
        first = self.ring(buyer="Ibu Sari", phone="0812-3456-7890").json()
        self.ring("b", buyer="", phone="+62 812 3456 7890")
        [customer] = self.new()
        self.assertEqual({s.customer for s in PosSale.objects.all()}, {customer})
        self.assertEqual({s.invoice.buyer_name for s in PosSale.objects.all()}, {"Ibu Sari"})
        self.assertEqual({s.invoice.order.customer for s in PosSale.objects.all()}, {customer})
        self.assertEqual(AuditLog.objects.filter(action="customer.created").count(), 1)
        self.assertTrue(first["whatsapp"].startswith("https://wa.me/6281234567890?text="))
        sale = PosSale.objects.get(idem_key="a")
        self.assertIn(f"/struk/{sale.token}/", unquote(first["whatsapp"]))
        self.assertContains(self.web.get(first["receipt"]), "Kirim WhatsApp")

    def test_a_name_alone_or_nothing_makes_no_customer(self):
        self.assertEqual(self.ring(buyer="Budi").json()["whatsapp"], "")
        self.ring("b")
        self.assertEqual(self.new(), [])
        self.assertEqual([s.invoice.buyer_name for s in PosSale.objects.order_by("sold_at")], ["Budi", pos.WALK_IN])

    def test_a_refused_sale_leaves_no_customer(self):
        refused = self.ring(buyer="Ibu Sari", phone="081234567890", lines=[{"id": self.kabel.pk, "qty": 999}],
            tenders=[{"method": "cash", "amount": 99_900_000}])
        self.assertEqual(refused.status_code, 400)
        self.assertEqual(self.ring(phone="0812").status_code, 400)
        self.assertEqual(self.new(), [])

    def test_the_cashier_finds_a_customer_by_name_or_number_and_sees_only_its_end(self):
        sari = Customer.objects.create(store=self.store, name="Ibu Sari", phone="+62 812-3456-7890")
        Customer.objects.create(store=self.store, name="Sari Lama", phone="0899", status=Customer.STATUS_BLOCKED)
        other = Store.objects.create(name="Lain", slug="lain", owner=self.owner)
        Customer.objects.create(store=other, name="Sari Lain", phone="081299999999")
        expected = [{"id": str(sari.pk), "name": "Ibu Sari", "company": "", "phone": "•••• 7890", "list": ""}]
        for text in ("sari", "0812345", "62 8123", "7890"):
            self.assertEqual(self.find(text), expected, text)
        self.assertEqual((self.find("sa"), self.find("Joko")), ([], []))
        self.assertEqual(self.ring(customer=str(sari.pk), buyer="Ibu Sari").status_code, 200)
        self.assertEqual(PosSale.objects.get().customer, sari)

    def test_junk_and_another_companys_customer_are_not_used(self):
        self.assertEqual(self.ring(customer="abc").status_code, 400)
        other = Store.objects.create(name="Lain", slug="lain", owner=self.owner)
        theirs = Customer.objects.create(store=other, name="Orang lain", phone="081299999999")
        self.ring("b", customer=str(theirs.pk))
        self.assertIsNone(PosSale.objects.get().customer)


class CustomerPriceTests(PosBase):
    """Worked example (PKP, shelf price with PPN): Toko Andi is on the list Grosir: Kabel at Rp90.000, everything else
    10% off, so Lampu Rp45.000. Two Kabel and a Lampu are Rp225.000, not Rp250.000."""

    def setUp(self):
        super().setUp()
        self.open()
        self.grosir = PriceList.objects.create(store=self.store, name="Grosir", discount_percent=10)
        PriceListItem.objects.create(price_list=self.grosir, product=self.kabel, price=90_000)
        self.andi = Customer.objects.create(store=self.store, name="Toko Andi", phone="081255556666", price_list=self.grosir)
        self.lines = [{"product": self.kabel, "qty": 2}, {"product": self.lampu, "qty": 1}]
        self.cash = [{"method": "cash", "amount": 300_000}]
        self.web = Client()
        self.web.force_login(self.kasir)
        self.url = reverse("merchant-pos-customers", args=[self.register.pk])

    def switch(self, on=True):
        pos.update_settings(self.outlet, prices_include_tax=True, rounding_step=0, max_discount_pct=10,
            customer_prices=on, actor=self.owner)

    def test_off_by_default_everyone_pays_the_shelf_price(self):
        self.assertEqual(self.sell(self.lines, self.cash, customer=self.andi).total, 250_000)
        self.assertEqual(self.web.get(self.url, {"harga": str(self.andi.pk)}).json(), {"prices": {}})
        self.assertEqual(self.web.get(self.url, {"q": "andi"}).json()["customers"][0]["list"], "")

    def test_on_the_picked_customer_pays_their_list(self):
        self.switch()
        self.assertEqual(self.web.get(self.url, {"q": "andi"}).json()["customers"][0]["list"], "Grosir")
        shown = self.web.get(self.url, {"harga": str(self.andi.pk)}).json()["prices"]
        self.assertEqual((shown[str(self.kabel.pk)], shown[str(self.lampu.pk)]), (90_000, 45_000))
        sale = self.sell(self.lines, self.cash, customer=self.andi)
        self.assertEqual((sale.total, sale.change), (225_000, 75_000))
        self.assertEqual(sale.invoice.total, 225_000)
        self.assertEqual(AuditLog.objects.filter(action="pos.sale").latest("pk").details["daftar_harga"], "Grosir")

    def test_a_walk_in_a_typed_number_and_a_switched_off_list_pay_the_shelf_price(self):
        self.switch()
        self.assertEqual(self.sell(self.lines, self.cash).total, 250_000)
        typed = self.sell(self.lines, self.cash, phone="0812 5555 6666")
        self.assertEqual((typed.customer, typed.total), (self.andi, 250_000))
        self.grosir.is_active = False
        self.grosir.save()
        self.andi.refresh_from_db()
        self.assertEqual(self.sell(self.lines, self.cash, customer=self.andi).total, 250_000)

    def test_a_cashier_still_cannot_type_a_price_of_their_own(self):
        self.switch()
        with self.assertRaisesMessage(pos.PosError, "Minta manajer"):
            self.sell([{"product": self.kabel, "qty": 1, "unit_price": 80_000}], self.cash, customer=self.andi)
        with self.assertRaisesMessage(pos.PosError, "Minta manajer"):          # the list price without the customer
            self.sell([{"product": self.kabel, "qty": 1, "unit_price": 90_000}], self.cash)

    def test_a_swap_stays_at_the_buyers_prices(self):
        self.switch()
        sale = self.sell([{"product": self.kabel, "qty": 1}], self.cash, customer=self.andi)
        self.switch(False)                                                    # changed since: the receipt decides
        new = pos.exchange_sale(sale, actor=self.owner, item=sale.invoice.items.get().pk, quantity=1,
            replacement_code=self.lampu.sku)
        self.assertEqual(new.change, 45_000)                                  # 90.000 paid, Lampu at 45.000

    def test_the_whole_catalog_is_priced_as_one_item_is(self):
        shoe = Product.objects.create(store=self.store, sku="LR", name="Lari", slug="lari", price=99_999)
        own = ProductVariant.objects.create(product=shoe, name="41", sku="LR-41", price=101_005)
        follows = ProductVariant.objects.create(product=shoe, name="42", sku="LR-42", price=88_888)
        PriceListItem.objects.create(price_list=self.grosir, product=shoe, variant=follows, price=70_000)
        shown = list_prices(self.grosir)
        for key, product, variant in ((f"v{own.pk}", shoe, own), (f"v{follows.pk}", shoe, follows),
                (str(self.kabel.pk), self.kabel, None), (str(self.lampu.pk), self.lampu, None)):
            self.assertEqual(shown[key], list_price(self.grosir, product, variant), key)

    def test_the_outlet_setting_is_saved_from_the_page(self):
        self.client.force_login(self.owner)
        url = reverse("merchant-pos-settings", args=[self.outlet.pk])
        self.client.post(url, {"prices_include_tax": "1", "rounding_step": "0", "max_discount_pct": "10", "customer_prices": "1"})
        self.assertTrue(pos.settings_for(self.outlet).customer_prices)
        self.assertContains(self.client.get(reverse("merchant-pos")), 'name="customer_prices" value="1" checked')
