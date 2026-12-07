"""A hand-kept sales book (one sheet per month, as a shop keeps "Stock Keluar" in Excel) read by Buat banyak invoice.

The book (made up here, shaped like the real one): title rows above the header, "Sales Chanel (Pilih Salah Satu)"
and "Adress" headers, a hint row under the header, a buyer cell merged over an order's two items without a No.
Pesanan, dates Excel stored day/month swapped, a text date with a doubled slash and a 2-digit year, a status typed
"Slaes", a Sample row, text in Ongkir, an empty Qty, a date dragged to 2029, a Tokopedia order without a buyer name,
a total row at the bottom, "Return" and "Barang Dari Gudang Toko B" typed in Ongkir, and a stock sheet ("Sales Nov":
SKU, Stock Awal, Current Stock) compared with the system after the import.

Stock: Kabel 100 in Gudang + 10 in Gudang Toko B, Lampu 100. The file sells Kabel 6 (one from Toko B) and Lampu 2 (a
third came back). Sheet: Kabel ends 104 = 110 − 6 (cocok); Lampu ends 90, the system 98 (selisih −8; it should have
held 92 before the file).
"""
import datetime
import io

from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from openpyxl import Workbook
from test_sales_docs import Base

from apps.catalog.models import InventoryLevel, Warehouse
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
    nov.append(["15/11/2026", "SHP-3", "LMP", 1, "Rudi", None, None, None, "Shopee Zenko", "Sales", None, "Return"])
    nov.append(["17/11/2026", "SHP-5", "LMP", None, "Ani", None, None, None, "Shopee Zenko", "Sales", None, "Return"])
    nov.append(["16/11/2026", "SHP-4", "KBL", 1, "Tono", None, None, None, "Shopee AB Shop", "Sales", None,
                "Barang Dari Gudang Toko B"])
    stock = wb.create_sheet("Sales Nov")
    stock.append(["Sales November 2026"])
    stock.append(["SKU", "Size", "Stock Awal 1/11/26", "Current Stock", datetime.datetime(2026, 11, 1)])
    stock.append(["KBL", "41", 110, 104, 1])
    stock.append(["LMP", "41", 95, 90, None])
    stock.append(["ZZZ-1", "42", 5, 5, None])
    buffer = io.BytesIO()
    wb.save(buffer)
    return SimpleUploadedFile("Stock Keluar.xlsx", buffer.getvalue())


class SalesBookTests(Base):
    def setUp(self):
        super().setUp()
        self.toko_b = Warehouse.objects.create(store=self.store, code="TB", name="Gudang Toko B")
        InventoryLevel.objects.create(warehouse=self.toko_b, product=self.kabel, on_hand=10)
        upload = book()
        text, self.notes = sheet_import.invoice_rows(self.store, upload)
        self.sheet = sheet_import.book_stock(upload)
        self.plans = invoice_batch.parse_paste(self.store, text)
        self.by_name = {p.buyer_name: p for p in self.plans}

    def test_every_month_sheet_is_read_and_the_rest_left_out(self):
        self.assertIn("2 sheet dibaca: Agustus, November.", self.notes)
        self.assertNotIn("(Pilih Salah Satu)", " ".join(p.buyer_name for p in self.plans))
        self.assertEqual(len(self.plans), 9)      # Budi, Sari, Andi, Tokopedia buyer, Rina, Eni, Wiwit, Rudi, Tono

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
        self.assertEqual(len(made), 7)
        main = InventoryLevel.objects.exclude(warehouse=self.toko_b).get(product=self.kabel)
        self.assertEqual(main.on_hand, 100 - 1 - 2 - 1 - 1)
        self.assertEqual(InventoryLevel.objects.get(warehouse=self.toko_b, product=self.kabel).on_hand, 9)
        rudi = next(i for i in made if i.buyer_name == "Rudi")
        self.assertEqual(rudi.credit_notes.count(), 1)       # "Return" in Ongkir: sold, then credited back

    def test_return_with_the_qty_emptied_is_not_a_sale(self):
        self.assertNotIn("Ani", self.by_name)
        self.assertTrue(any("Return dengan Qty kosong (November baris 5)" in note for note in self.notes))

    def test_return_and_warehouse_remarks(self):
        rudi, tono = self.by_name["Rudi"], self.by_name["Tono"]
        self.assertEqual((rudi.returned, rudi.errors), ([0], []))
        self.assertEqual(tono.warehouse, self.toko_b)
        self.assertIsNone(self.by_name["Budi"].warehouse)
        sent = next(note for note in self.notes if "kirim ke gudang/mitra" in note)
        self.assertIn("Agustus baris 11", sent)              # Rina: "Ke Gudang AB Shop" is asked, still a sale
        self.assertTrue(any("dikirim dari gudang lain (Toko B)" in note for note in self.notes))

    def test_the_stock_sheet_is_compared_with_the_system_after_the_file(self):
        self.assertEqual(self.sheet["sheet"], "Sales Nov")
        check = invoice_batch.book_stock_check(self.store, self.sheet["rows"], self.plans)
        self.assertEqual(check["matched"], 1)
        (lampu,) = check["different"]
        self.assertEqual((lampu.sku, lampu.system, lampu.sold, lampu.after, lampu.difference, lampu.needed_start),
            ("LMP", 100, 2, 98, -8, 92))
        self.assertEqual([r.sku for r in check["unknown"]], ["ZZZ-1"])

    def test_a_short_code_is_suggested_as_its_only_longer_catalog_sku(self):
        catalog = ["m2601-41-black", "m2601-42-black", "kbl"]
        self.assertEqual(invoice_batch.suggest_sku("M2601-41", catalog), "m2601-41-black")
        self.assertEqual(invoice_batch.suggest_sku("M2601", catalog), "")    # two fit: not guessed

    def test_the_page_shows_the_stock_sheet(self):
        self.client.force_login(self.owner)
        page = self.client.post(reverse("merchant-invoice-batch"), {"action": "upload", "cara": "tempel",
            "file": book()})
        self.assertContains(page, "Stok di sheet “Sales Nov” dibanding sistem")
        self.assertContains(page, "Dikirim dari Gudang Toko B")
