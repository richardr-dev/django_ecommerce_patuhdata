"""Impor supplier and Impor tagihan pembelian: suppliers by code or name, bills through create_bill (and receive_bill
for goods), Accurate's layouts read, nothing saved while a row is wrong."""
import io
from datetime import date
from decimal import Decimal

from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from openpyxl import Workbook
from test_sales_docs import Base

from apps.accounting import bill_import, supplier_import
from apps.accounting.models import Bill, JournalLine, Supplier

D = Decimal


def xlsx(rows, name="f.xlsx"):
    book = Workbook()
    for row in rows:
        book.active.append(row)
    buffer = io.BytesIO()
    book.save(buffer)
    return SimpleUploadedFile(name, buffer.getvalue())


class SupplierImportTests(Base):
    def test_accurate_headers_create_then_a_reimport_updates_by_code(self):
        rows = [{"id pemasok": "V.00001", "nama": "PT Sumber Kulit", "handphone": "0812-111", "syarat pembayaran": "30 hari",
                 "kota": "Tangerang"}]
        self.assertEqual(supplier_import.import_suppliers(self.store, supplier_import.parse(rows)), (1, 0))
        supplier = Supplier.objects.get(store=self.store, code="V.00001")
        self.assertEqual((supplier.phone, supplier.payment_terms_days, supplier.address), ("0812111", 30, "Tangerang"))
        again = [{"kode_supplier": "V.00001", "nama": "PT Sumber Kulit Jaya", "email": "a@b.id"}]
        self.assertEqual(supplier_import.import_suppliers(self.store, supplier_import.parse(again)), (0, 1))
        supplier.refresh_from_db()
        self.assertEqual((supplier.name, supplier.email, supplier.payment_terms_days), ("PT Sumber Kulit Jaya", "a@b.id", 30))

    def test_a_row_without_a_name_stops_everything(self):
        with self.assertRaisesRegex(ValueError, "Baris 3: nama supplier wajib"):
            supplier_import.parse([{"nama": "A"}, {"kode_supplier": "V.9"}])


class BillImportTests(Base):
    def setUp(self):
        super().setUp()
        self.supplier = Supplier.objects.create(store=self.store, name="PT Sumber", code="V.00001", payment_terms_days=30)

    def test_rows_of_one_bill_make_one_bill_that_receives_its_goods(self):
        text = ("FB-1;V.00001;02/06/2026;;KBL;10;50000;;55000;Restock\n"
                "FB-1;V.00001;;;LMP;4;30000;20000;;\n")
        plans = bill_import.plan(self.store, text)
        self.assertEqual(len(plans), 1)
        bill_plan = plans[0]
        self.assertTrue(bill_plan.ok, bill_plan.errors)
        self.assertEqual((bill_plan.subtotal, bill_plan.tax, bill_plan.due_date), (D(600000), D(55000), date(2026, 7, 2)))
        self.assertEqual(bill_plan.lines[1]["unit_price"], D(25000))     # 4 × 30.000 − 20.000 discount
        before = self.on_hand(self.kabel)
        made = bill_import.create_all(self.store, plans, receive=True)
        bill = made[0]
        self.assertEqual((bill.number, bill.category, bill.total), ("FB-1", "1400", D(655000)))
        self.assertEqual(self.on_hand(self.kabel), before + 10)
        self.assertTrue(JournalLine.objects.filter(entry__source_type="bill", entry__source_id=str(bill.pk),
            account__code="1400").exists())

    def test_a_cost_only_bill_goes_to_the_chosen_account_and_a_new_supplier_is_added(self):
        plans = bill_import.plan(self.store, "KD-7;CV Kardus;03/06/2026;;Kardus sepatu;200;2500;;;\n", add_vat=True)
        self.assertTrue(plans[0].new_supplier)
        self.assertEqual(plans[0].tax, D(55000))                          # 11% of 500.000
        bill = bill_import.create_all(self.store, plans, cost_category="6500")[0]
        self.assertEqual((bill.category, bill.supplier.name), ("6500", "CV Kardus"))

    def test_mistakes_are_named_and_nothing_is_saved(self):
        bill_import.create_all(self.store, bill_import.plan(self.store, "FB-9;V.00001;;;KBL;1;50000;;;\n"))
        plans = bill_import.plan(self.store, "FB-9;V.00001;;;KBL;1;50000;;;\nFB-10;V.00001;;;Jasa;1;;;;\n")
        self.assertIn("sudah ada", plans[0].errors[0])
        self.assertIn("isi harga beli", plans[1].errors[0])
        with self.assertRaises(bill_import.BillImportError):
            bill_import.create_all(self.store, plans)
        self.assertEqual(Bill.objects.filter(store=self.store).count(), 1)

    def test_accurate_purchase_file_continues_rows_and_reads_expenses(self):
        head = ["VENDOR NO", "NUMBER", "DATE", "ITEM:ITEM NO", "ITEM:QUANTITY", "ITEM:UNITPRICE", "EXPENSE:EXPENSE VALUE",
                "EXPENSE:EXPENSE NAME"]
        text, notes = bill_import.rows_from_file(xlsx([head,
            ["V.00001", "PI.1", "05/06/2026", "KBL", 2, 50000, 15000, "Ongkos angkut"],
            ["", "", "", "LMP", 1, 30000, "", ""]]))
        self.assertTrue(any("sistem lama" in n for n in notes))
        plans = bill_import.plan(self.store, text)
        self.assertEqual((len(plans), plans[0].number, [line["description"] for line in plans[0].lines]),
            (1, "PI.1", ["Kabel", "Ongkos angkut", "Lampu"]))

    def test_the_pages_check_then_import_and_appear_on_impor_data(self):
        self.client.force_login(self.owner)
        upload = xlsx([["No. tagihan", "Supplier", "Tanggal", "SKU", "Jumlah", "Harga"],
            ["FB-20", "V.00001", "02/06/2026", "KBL", 3, 50000]])
        page = self.client.post(reverse("merchant-bill-import"), {"action": "upload", "file": upload})
        self.assertContains(page, "Impor 1 tagihan")
        self.assertEqual(Bill.objects.count(), 0)
        idem = page.context["idem_key"]
        self.client.post(reverse("merchant-bill-import"), {"action": "create", "rows": page.context["post"]["rows"],
            "idem": idem, "receive": "1", "cost_category": "6900"})
        self.assertEqual(Bill.objects.get().number, "FB-20")
        hub = self.client.get(reverse("merchant-import-hub"))
        self.assertContains(hub, "Tagihan pembelian")
        self.assertContains(hub, "Supplier")
        self.assertEqual(self.client.get(reverse("merchant-supplier-import")).status_code, 200)
        self.assertContains(self.client.get(reverse("merchant-bill-import-template") + "?format=csv"), "No. tagihan")
