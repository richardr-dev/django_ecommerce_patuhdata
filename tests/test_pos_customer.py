"""The buyer at the register (``pos.find_customers`` / ``pos.customer_for``).

Worked example: Ibu Sari buys a Kabel and gives 0812-3456-7890. She becomes a customer, the receipt and its invoice
carry her, and WhatsApp opens with her e-receipt. Next week +62 812 3456 7890 is the same Ibu Sari, not a second one."""
import json
from urllib.parse import unquote

from django.test import Client
from django.urls import reverse
from test_pos import PosBase

from apps.pos import services as pos
from apps.pos.models import PosSale
from apps.shops.models import AuditLog, Customer, Store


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
        expected = [{"id": str(sari.pk), "name": "Ibu Sari", "company": "", "phone": "•••• 7890"}]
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
