"""Retur Faktur Pajak Masukan for Coretax: the month's purchase returns written in DJP's own Excel template
(Sample Retur Faktur PM Template v1.1, converter v1.6), what needs checking on a separate sheet."""
import io
from decimal import Decimal

from django.urls import reverse
from openpyxl import load_workbook
from test_supplier_notes import DebitNoteTests

from apps.accounting import supplier_notes
from apps.tax import faktur

D = Decimal


class ReturMasukanTests(DebitNoteTests):
    def returned(self, number="04002500000348920", npwp="0123456789012345"):
        self.bill.number = number
        self.bill.save(update_fields=["number"])
        self.supplier.npwp = npwp
        self.supplier.save(update_fields=["npwp"])
        return supplier_notes.create_debit_note(self.bill, quantities={self.item.pk: 4}, reason="rusak",
            note_date=self.today, actor=self.owner)

    def test_the_template_is_filled_like_djps_sample(self):
        self.returned()
        book, count = faktur.retur_masukan_workbook(self.store, self.today.year, self.today.month)
        self.assertEqual(count, 1)
        self.assertEqual(book.sheetnames, ["Retur", "DetailRetur", "Periksa"])
        def trim(row):
            row = list(row)
            while row and row[-1] is None:
                row.pop()
            return row
        head = [trim(r) for r in book["Retur"].iter_rows(values_only=True)]
        self.assertEqual(head[0], ["NPWP Pembeli", "0123456789012345"])
        self.assertEqual(head[1][:8], ["trancationdocdata"] * 7 + ["footer"])
        self.assertEqual(head[2], faktur.RETUR_HEAD)
        # 4 x 100.000 = DPP 400.000; since 2025 DPP Nilai Lain 11/12 = 366.666,67 at 12% = PPN 44.000 (the note's)
        self.assertEqual(head[3][:3], ["1", "04002500000348920", "0123456789012345"])
        self.assertEqual(head[3][4:12], [D(400000), D("366666.67"), D(44000), 0, D(400000), D("366666.67"), D(44000), 0])
        self.assertEqual(head[4], ["END"])
        detail = [trim(r) for r in book["DetailRetur"].iter_rows(values_only=True)]
        self.assertEqual(detail[0], faktur.DETAIL_HEAD)
        self.assertEqual(detail[1], [1, "A", "Kabel", "000000", D(10), "UM.0018", D(100000), D(4), 0, D(400000), "Yes",
            D("366666.67"), D(44000), 0, 0])
        self.assertEqual(detail[2], ["END"])
        checks = [r[1] for r in book["Periksa"].iter_rows(min_row=2, values_only=True) if r[0]]
        self.assertEqual(len(checks), 1)        # only the unit / flag reminder: number, NPWP and PPN are right
        self.assertIn("samakan dengan faktur penjual", checks[0])

    def test_wrong_faktur_number_and_npwp_are_listed(self):
        self.returned(number="INV-77", npwp="12.345")
        returns, problems = faktur.retur_masukan(self.store, self.today.year, self.today.month)
        self.assertEqual(len(returns), 1)
        texts = " ".join(text for _n, text in problems)
        self.assertIn("harus 17 digit", texts)
        self.assertIn("NPWP PT Kabel harus 16 digit", texts)

    def test_the_spt_page_downloads_it(self):
        self.client.force_login(self.owner)
        url = reverse("merchant-retur-masukan") + f"?month={self.today:%Y-%m}"
        self.assertEqual(self.client.get(url).status_code, 302)          # nothing returned yet
        self.returned()
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertIn("retur-faktur-masukan", response["Content-Disposition"])
        self.assertEqual(load_workbook(io.BytesIO(response.content)).sheetnames[:2], ["Retur", "DetailRetur"])
        self.assertContains(self.client.get(reverse("merchant-spt-ppn")), "Retur masukan (Excel Coretax)")


