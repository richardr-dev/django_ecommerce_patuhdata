"""Hasil pemeriksaan (audit steps 7-8, the parts that need no official rates): follow-up per order and the one page.

Worked example: the shop of ``test_order_recon`` (10% admin, PPh 22 0,5%, orders of 100.000):
S1 released 89.000 (cocok), S2 released 80.000 (9.500 short), S3 sold 20 days ago and not released, S4 released 50.000
and then cancelled. Sold 300.000 − not released 100.000 − deductions (11.000 + 20.000) = 169.000 released.
"""
import zipfile
from datetime import timedelta
from decimal import Decimal
from io import BytesIO

from django.contrib.auth.models import User
from django.urls import reverse
from django.utils import timezone
from openpyxl import load_workbook

from apps.channels import order_checks, order_recon, recon
from apps.channels.income import import_income
from apps.channels.models import ChannelOrder, OrderCheck
from apps.channels.parsers.income import IncomeRow
from apps.orders.models import Order
from apps.shops import data_export
from apps.shops.models import AuditLog, StoreStaff
from tests import test_order_recon

D = Decimal


class OrderCheckTests(test_order_recon.OrderReconTests):
    # The parent's setUp only; its tests run in their own file.
    for _name in [name for name in dir(test_order_recon.OrderReconTests) if name.startswith("test_")]:
        locals()[_name] = None
    del _name

    def page(self, **kw):
        return order_checks.build([self.channel], self.today - timedelta(days=30), self.today, **kw)

    def order(self, number):
        return ChannelOrder.objects.get(external_order_id=number)

    def save(self, number, kind, status, **kw):
        return order_checks.save(self.channel, self.order(number).pk, kind, status, actor=self.owner, **kw)

    def test_the_page_adds_up(self):
        data = self.page()
        m = data["money"]
        self.assertEqual((m["sold"], m["returns"], m["unreleased"], m["deducted"], m["net"], m["rest"]),
            (D(300000), 0, D(100000), D(31000), D(169000), 0))
        self.assertEqual(sum(a for _, a in order_checks.money_rows(data)), m["net"])
        self.assertEqual(sum(d["total"] for d in data["deductions"]), m["deducted"])
        self.assertEqual(data["deducted_pct"], D("15.5"))            # 31.000 of the 200.000 released
        self.assertEqual(m["on_cancelled"], D(50000))
        self.assertEqual([(f.row.number, f.kind, f.amount) for f in data["findings"]],
            [("S3", "telat", D(100000)), ("S4", "batal", D(50000)), ("S2", "kurang", D(9500))])
        self.assertEqual((data["difference"], data["recovered"]), (D(9500), 0))
        self.assertTrue(any(text.startswith("1 pesanan batal") for text in data["unchecked"]))
        self.assertTrue(any("Kalkulator harga hari ini" in text for text in data["unchecked"]))

    def test_found_and_recovered_are_counted_apart(self):
        self.save("S2", "kurang", "claimed", note="Tiket 123")
        data = self.page()
        self.assertEqual((data["difference"], data["recovered"], data["by_status"]["claimed"]), (D(9500), 0, 1))
        self.save("S2", "kurang", "recovered", recovered=D(6000))
        data = self.page()
        self.assertEqual((data["difference"], data["recovered"]), (D(9500), D(6000)))
        self.assertNotIn("S2", [f.row.number for f in data["top"]])
        self.save("S2", "kurang", "explained", note="Tarif memang naik")
        data = self.page()
        self.assertEqual((data["difference"], data["recovered"]), (0, 0))      # explained: no difference any more
        self.assertEqual(OrderCheck.objects.count(), 1)

    def test_refused_with_a_reason(self):
        for number, kind, status, kw, words in (
                ("S2", "kurang", "recovered", {"recovered": D(9501)}, "lebih besar"),
                ("S2", "kurang", "recovered", {}, "Isi jumlah"),
                ("S2", "kurang", "ignored", {"note": "ya"}, "alasannya"),
                ("S4", "batal", "recovered", {"recovered": D(1)}, "pesanan batal"),
                ("S1", "kurang", "claimed", {}, "sudah cocok"),
                ("S2", "xx", "claimed", {}, "Pilih")):
            with self.subTest(number=number, status=status), self.assertRaisesMessage(order_checks.CheckError, words):
                self.save(number, kind, status, **kw)
        self.assertFalse(OrderCheck.objects.exists())

    def test_a_claim_stays_with_its_amount_after_the_money_came(self):
        """S3 is claimed, then released in full: the finding is no longer detected, what was found is kept."""
        self.save("S3", "telat", "claimed")
        import_income(self.channel, [IncomeRow(order_id="S3", net=D(89500), released_on=self.today,
            fees={"pph22": D(500)}, line=4)])
        finding = next(f for f in self.page()["findings"] if f.row.number == "S3")
        self.assertEqual((finding.detected, finding.amount, finding.status), (False, D(100000), "claimed"))
        self.save("S3", "telat", "open")
        self.assertNotIn("S3", [f.row.number for f in self.page()["findings"]])

    def test_a_past_month_still_shows_an_order_that_never_paid(self):
        """Sold on the last days of a month and never released: late today, also in that month's own view."""
        placed = self.today - timedelta(days=20)
        rows = order_recon.build(self.channel, placed, placed + timedelta(days=2))["rows"]
        self.assertEqual([(r.number, r.status, r.days) for r in rows], [("S3", "telat", 20)])
        self.assertTrue(recon.unreleased(self.channel, end=placed + timedelta(days=2))[0]["late"])

    def test_screen_save_and_downloads(self):
        Order.objects.filter(channel_order__external_order_id="S3").update(created_at=timezone.now())
        url = reverse("merchant-order-checks") + f"?month={self.today:%Y-%m}"
        page = self.client.get(url)
        self.assertContains(page, "Yang tidak bisa dicek")
        self.assertContains(page, "data-check", count=2 + 1)       # S2, S4 and the script's own selector
        save = reverse("merchant-order-check-save", args=[self.channel.pk])
        self.client.post(save, {"order": self.order("S2").pk, "kind": "kurang", "status": "recovered",
            "recovered": "9.500", "note": "=1+1", "next": url})
        self.assertEqual(OrderCheck.objects.get().recovered, D(9500))
        self.assertTrue(AuditLog.objects.filter(action="order_check.updated").exists())
        self.assertEqual(self.client.post(save, {"order": "x"}).status_code, 404)
        away = self.client.post(save, {"order": self.order("S2").pk, "kind": "kurang", "status": "claimed",
            "note": "=1+1", "next": "https://jahat.example"})
        self.assertEqual(away.url, reverse("merchant-order-checks"))
        book = load_workbook(BytesIO(self.client.get(url + "&format=xlsx").content))
        self.assertEqual(book.sheetnames, ["Hasil pemeriksaan", "Daftar perlu dicek", "File yang dipakai"])
        cells = [c.value for row in book["Daftar perlu dicek"].iter_rows() for c in row]
        self.assertIn("'=1+1", cells)
        self.assertTrue(self.client.get(url + "&format=pdf").content.startswith(b"%PDF"))
        self.assertEqual(AuditLog.objects.filter(action="order_check.exported").count(), 2)

    def test_who_may_read_and_who_may_change(self):
        save = reverse("merchant-order-check-save", args=[self.channel.pk])
        body = {"order": self.order("S2").pk, "kind": "kurang", "status": "claimed"}
        reader = User.objects.create_user("baca")
        StoreStaff.objects.create(store=self.store, user=reader, role="accountant")
        self.client.force_login(reader)
        self.assertNotContains(self.client.get(reverse("merchant-order-checks")), "oc-dialog")
        self.assertNotEqual(self.client.post(save, body).status_code, 302)
        other = User.objects.create_user("lain")
        from apps.shops.models import Store
        Store.objects.create(owner=other, name="Lain", slug="lain-oc")
        self.client.force_login(other)
        self.assertEqual(self.client.post(save, body).status_code, 404)
        self.assertNotContains(self.client.get(reverse("merchant-order-checks") + f"?toko={self.channel.pk}"), "S2")
        self.assertFalse(OrderCheck.objects.exists())

    def test_it_goes_with_the_full_export(self):
        self.save("S2", "kurang", "claimed", note="Tiket 123")
        buffer = BytesIO()
        data_export.build(self.store, buffer)
        text = zipfile.ZipFile(buffer).read("tindak_lanjut_pesanan_marketplace.csv").decode()
        self.assertIn("Tiket 123", text)
