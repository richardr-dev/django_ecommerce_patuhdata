"""Penjualan per outlet (``pos/outlet_report.py``).

Worked example (shelf prices with PPN): two receipts of one Kabel at Rp100.000 and one Lampu at Rp50.000, the Lampu voided,
then one Kabel brought back: sold 200.000, returned 100.000, net 100.000 over 2 receipts, averaging 100.000."""
from decimal import Decimal

from django.test import Client
from django.urls import reverse
from django.utils import timezone
from test_pos import PosBase

from apps.pos import outlet_report
from apps.pos import services as pos


class OutletReportTests(PosBase):
    def setUp(self):
        super().setUp()
        self.open()
        self.sell()
        sale = self.sell()
        lamp = self.sell([{"product": self.lampu, "qty": 1}], [{"method": "cash", "amount": 50_000}])
        pos.void_sale(lamp, actor=self.kasir, reason="salah barang")
        pos.refund_sale(sale, actor=self.owner, lines=[{"item": sale.invoice.items.get().pk, "quantity": 1, "restock": True}])
        self.today = timezone.localdate()

    def test_the_worked_example_adds_up_every_way(self):
        report = outlet_report.build(self.store, self.owner, self.today, self.today)
        total, [outlet], [cashier] = report["total"], report["outlets"], report["cashiers"]
        for row in (total, outlet, cashier):
            self.assertEqual((row["count"], row["sold"], row["returned"], row["net"], row["voids"], row["voided"]),
                (2, Decimal(200_000), Decimal(100_000), Decimal(100_000), 1, Decimal(50_000)))
        self.assertEqual((total["average"], outlet["name"]), (Decimal(100_000), "Outlet Kemang"))
        self.assertEqual(sum(m["total"] for m in report["methods"]), total["sold"])
        self.assertEqual(sum(b["net"] for b in report["buckets"]), total["net"])

    def test_the_page_the_csv_and_who_may_open_it(self):
        web, url = Client(), reverse("merchant-pos-outlet-report")
        web.force_login(self.owner)
        self.assertContains(web.get(url), "Outlet Kemang")
        self.assertContains(web.get(reverse("merchant-pos")), url)
        self.assertEqual(len(web.get(url + "?format=csv").content.decode().splitlines()), 4)   # head, outlet, cashier, sum
        self.assertEqual(web.get(url + "?start=2026-13-45&end=x").status_code, 200)
        web.force_login(self.kasir)
        self.assertEqual(web.get(url).status_code, 404)
