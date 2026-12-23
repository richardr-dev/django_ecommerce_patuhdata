"""Kasir without a connection: receipts kept on the tablet arrive later (``static/js/pos.js``, ``pos-sw.js``).

Worked example: the shop's internet drops at 14.05. Rina sells 2 Kabel at Rp100.000 for cash and the tablet keeps the
receipt. When it arrives the sale is booked once, however often it is sent: stock 20 - 2 = 18, drawer Rp500.000 +
Rp200.000, and the invoice notes when and by whom it was sold."""
import json
from decimal import Decimal

from django.test import Client
from django.urls import reverse
from test_pos import PosBase

from apps.pos import services as pos
from apps.pos.models import PosSale
from apps.shops.models import AuditLog


class OfflineReceiptTests(PosBase):
    def setUp(self):
        super().setUp()
        self.shift = self.open()
        self.url = reverse("merchant-pos-sell", args=[self.register.pk])
        self.body = {"idem": "offline-1", "discount": 0, "buyer": "", "tenders": [{"method": "cash", "amount": 200_000}],
            "lines": [{"id": self.kabel.pk, "qty": 2, "discount": 0, "price": 100_000}],
            "offline": {"at": "2026-12-23T07:05:00.000Z", "by": "Rina"}}

    def send(self, body=None, user=None):
        client = Client()
        client.force_login(user or self.kasir)
        return client.post(self.url, json.dumps(body or self.body), content_type="application/json")

    def test_a_kept_receipt_is_booked_once_and_remembers_when_it_was_sold(self):
        first, again = self.send(), self.send()
        self.assertEqual((first.status_code, again.status_code), (200, 200))
        self.assertEqual(first.json()["number"], again.json()["number"])
        sale = PosSale.objects.get()
        self.assertEqual(sale.invoice.notes, "Dijual saat offline 23/12/2026 14.05 oleh Rina")
        self.assertEqual((self.shelf(self.outlet, self.kabel), pos.drawer_balance(self.register)), (18, Decimal(700_000)))

    def test_an_unreadable_time_does_not_stop_the_receipt(self):
        self.body["offline"] = {"at": "kemarin", "by": ""}
        self.assertEqual(self.send().status_code, 200)
        self.assertEqual(PosSale.objects.get().invoice.notes, "Dijual saat offline")

    def test_a_price_changed_meanwhile_waits_for_a_manager_who_books_what_was_paid(self):
        self.kabel.price = Decimal(120_000)
        self.kabel.save()
        refused = self.send()
        self.assertEqual(refused.status_code, 400)
        self.assertIn("Minta manajer", refused.json()["error"])
        self.assertEqual(self.send(user=self.owner).status_code, 200)
        self.assertEqual(PosSale.objects.get().total, Decimal(200_000))

    def test_only_a_manager_drops_a_receipt_and_the_log_keeps_it(self):
        drop = {"drop": "offline-1", "reason": "Pembeli batal, uang kembali", "total": 200_000, "items": "2 x Kabel",
            "offline": self.body["offline"]}
        self.assertEqual(self.send(drop).status_code, 403)
        self.assertEqual(self.send({**drop, "reason": "x"}, self.owner).status_code, 400)
        self.assertEqual(self.send(drop, self.owner).json(), {"dropped": True})
        log = AuditLog.objects.get(store=self.store, action="pos.offline_dropped")
        self.assertEqual((log.details["total"], log.details["reason"]), ("200000", "Pembeli batal, uang kembali"))
        self.send()                                                        # one that did arrive is never "dropped"
        self.assertEqual(self.send(drop, self.owner).json(), {"dropped": False})
        self.assertEqual(AuditLog.objects.filter(action="pos.offline_dropped").count(), 1)

    def test_the_worker_script_may_cover_the_selling_pages_only(self):
        answer = Client().get(reverse("pos-worker"))
        self.assertEqual((answer.status_code, answer["Service-Worker-Allowed"]), (200, "/books/pos/"))
        self.assertIn("javascript", answer["Content-Type"])
        self.assertIn(b"pd-pos-1", answer.content)
