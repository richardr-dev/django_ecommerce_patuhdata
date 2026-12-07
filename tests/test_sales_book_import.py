"""A hand-kept sales book (one sheet per month, as a shop keeps "Stock Keluar" in Excel) read by Buat banyak invoice.

The book (made up here, shaped like the real one): title rows above the header, "Sales Chanel (Pilih Salah Satu)"
and "Adress" headers, a hint row under the header, a buyer cell merged over an order's two items without a No.
Pesanan, dates Excel stored day/month swapped, a text date with a doubled slash and a 2-digit year, a status typed
"Slaes", a Sample row, text in Ongkir, an empty Qty, a date dragged to 2029, a Tokopedia order without a buyer name,
a total row at the bottom, and a stock summary sheet that is not a sales sheet.
"""
import datetime
import io

from django.core.files.uploadedfile import SimpleUploadedFile
from openpyxl import Workbook
from test_sales_docs import Base

from apps.tax import invoice_batch, sheet_import

HEAD = ["Date", "No. Pesanan", "SKU", "Qty", "Customer Name", "Phone Number", "Adress", "Provinsi",
        "Sales Chanel (Pilih Salah Satu)", "Status", "Description (Isi Jika ada)", "Ongkir"]


def book():
    wb = Workbook()
    aug = wb.active
    aug.title = "Agustus"
    aug.append(["STOCK KELUAR AGUSTUS 2026"])
    aug.append([])
    aug.append(HEAD)
    aug.append([None, None, None, None, None, None, None, None, "(Pilih Salah Satu)"])
    aug.append([datetime.datetime(2026, 3, 8), None, "KBL", 1, "Budi", "0812", "Jl. A", "Jawa Barat",
                "Shopee AB Shop", "Sales", None, 15_000])                          # 3 Aug stored as 8 Mar
    aug.append(["16//8/26", None, "KBL", 2, "Sari", None, None, None, "TV AB Shop", "Slaes", None, None])
    aug.append(["17/8/2026", None, "KBL", 1, "Andi", None, None, None, "Toko Pedia Zenko", "Sales", None, None])
    aug.append(["17/8/2026", None, "LMP", 1, None, None, None, None, "Toko Pedia Zenko", "Sales", None, None])
    aug.merge_cells("E7:E8")                                                      # Andi: two items, one order
    aug.append(["18/8/2026", None, "LMP", 1, None, None, None, None, "Tokopedia Zenko", "Sales", None, None])
    aug.append(["19/8/2026", None, "KBL", 1, "Devan", None, None, None, "Direct", "Sample", None, None])
    aug.append(["20/8/2026", None, "KBL", 1, "Rina", None, None, None, "Direct", "Sales", None,
                "Ke Gudang AB Shop"])
    aug.append([None, None, None, 7, None, None, None, None, None, None, None, 15_000])   # the sheet's totals
    nov = wb.create_sheet("November")
    nov.append(HEAD)
    nov.append(["14/11/2026", "SHP-1", "KBL", None, "Eni", None, None, None, "Shopee Zenko", "Sales", None, None])
    nov.append(["14/11/2029", "SHP-2", "KBL", 1, "Wiwit", None, None, None, "Shopee Zenko", "Sales", None, None])
    stock = wb.create_sheet("Sales Nov")
    stock.append(["SKU", "Size", "Stock Awal 1/11/26", "Current Stock"])
    stock.append(["KBL-Black", "41", 10, 8])
    buffer = io.BytesIO()
    wb.save(buffer)
    return SimpleUploadedFile("Stock Keluar.xlsx", buffer.getvalue())


class SalesBookTests(Base):
    def setUp(self):
        super().setUp()
        text, self.notes = sheet_import.invoice_rows(self.store, book())
        self.plans = invoice_batch.parse_paste(self.store, text)
        self.by_name = {p.buyer_name: p for p in self.plans}

    def test_every_month_sheet_is_read_and_the_rest_left_out(self):
        self.assertIn("2 sheet dibaca: Agustus, November.", self.notes)
        self.assertNotIn("(Pilih Salah Satu)", " ".join(p.buyer_name for p in self.plans))
        self.assertEqual(len(self.plans), 7)      # Budi, Sari, Andi, Tokopedia buyer, Rina, Eni, Wiwit

    def test_dates_excel_swapped_are_put_back_and_text_dates_read(self):
        self.assertEqual(self.by_name["Budi"].issued_on, datetime.date(2026, 8, 3))
        self.assertEqual(self.by_name["Sari"].issued_on, datetime.date(2026, 8, 16))
        self.assertTrue(any("tertukar" in note for note in self.notes))

    def test_a_merged_buyer_is_one_invoice_and_a_buyer_left_out_is_named_by_channel(self):
        andi = self.by_name["Andi"]
        self.assertEqual(len(andi.lines), 2)
        self.assertEqual(andi.channel, "tokopedia")           # "Toko Pedia" reads as Tokopedia
        unnamed = self.by_name["Pembeli Tokopedia Zenko"]
        self.assertEqual((unnamed.channel, unnamed.errors), ("tokopedia", []))

    def test_typo_status_sells_and_sample_is_left_for_penyesuaian(self):
        self.assertEqual(self.by_name["Sari"].errors, [])
        self.assertNotIn("Devan", self.by_name)
        self.assertTrue(any("Sample" in note and "Penyesuaian stok" in note for note in self.notes))

    def test_text_in_ongkir_is_a_remark_and_the_total_row_is_skipped(self):
        self.assertEqual(self.by_name["Rina"].shipping_cost, 0)
        self.assertTrue(any("Ke Gudang AB Shop" in note for note in self.notes))
        self.assertEqual(self.by_name["Budi"].shipping_cost, 15_000)

    def test_missing_qty_and_impossible_dates_are_errors_naming_the_sheet_row(self):
        self.assertIn("November baris 2", " ".join(self.by_name["Eni"].errors))
        wiwit = " ".join(self.by_name["Wiwit"].errors)
        self.assertIn("belum terjadi", wiwit)
        self.assertIn("November baris 3", wiwit)

    def test_the_clean_invoices_are_made(self):
        good = [p for p in self.plans if not p.errors]
        made = invoice_batch.create_all(self.store, good, actor=self.owner)
        self.assertEqual(len(made), 5)
        self.assertEqual(self.on_hand(self.kabel), 100 - 1 - 2 - 1 - 1)
