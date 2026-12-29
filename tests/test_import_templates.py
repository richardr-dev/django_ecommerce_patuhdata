"""Our own import templates (user decision 2026-12-13: "remove the name Accurate, generate and differentiate the
template as our own"): every import downloads one Excel workbook laid out the same way (its sheet first and empty,
Contoh, Petunjuk under the system's name), and the Contoh rows, put in the first sheet, go through each reader as
the template promises. No screen of the imports names another product."""
import io
import json

from django.conf import settings
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from openpyxl import load_workbook
from test_sales_docs import Base

from apps.accounting import (
    bill_import,
    cash_import,
    opening_paste,
    opening_stock,
    supplier_import,
    trial_balance,
)
from apps.catalog.models import Product
from apps.shops import import_templates
from apps.shops.models import Customer
from apps.tax import sheet_import

URLS = {"suppliers": "merchant-supplier-import-template", "bills": "merchant-bill-import-template",
        "customers": "merchant-customer-import-template", "receipts": "merchant-receipt-import-template",
        "products": "merchant-product-import-template"}


def as_upload(book, sheet="Contoh"):
    """The workbook with the Contoh rows typed into its first sheet, as a person fills it."""
    first, sample = book.worksheets[0], book[sheet]
    for number, row in enumerate(sample.iter_rows(min_row=2, values_only=True), start=2):
        for column, value in enumerate(row, start=1):
            first.cell(number, column, value)
    out = io.BytesIO()
    book.save(out)
    return SimpleUploadedFile("isi.xlsx", out.getvalue())


class ImportTemplateTests(Base):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.owner)

    def download(self, key):
        url = reverse(URLS[key]) if key in URLS else reverse("merchant-import-template", args=[key])
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200, key)
        self.assertIn(".xlsx", response["Content-Disposition"])
        return load_workbook(io.BytesIO(response.content))

    def test_every_template_is_our_own_workbook(self):
        for key, template in import_templates.TEMPLATES.items():
            book = self.download(key)
            first = book.worksheets[0]
            self.assertEqual([s.title for s in book.worksheets], [template.sheet, "Contoh", "Petunjuk"], key)
            self.assertEqual([c.value for c in first[1]], [c.title for c in template.columns], key)
            self.assertFalse(any(v is not None for row in first.iter_rows(min_row=2, values_only=True) for v in row),
                key)                                                   # empty: nothing to delete before use
            self.assertEqual(book["Contoh"].max_row, len(template.examples) + 1, key)
            self.assertIn(settings.PLATFORM_NAME, book["Petunjuk"]["A1"].value)
            self.assertIn(settings.PLATFORM_NAME, book.properties.title)
            text = " ".join(str(c.value) for s in book.worksheets for row in s.iter_rows() for c in row if c.value)
            self.assertNotIn("Accurate", text, key)
            required = next(c for c in template.columns if c.required)
            cell = first.cell(1, template.columns.index(required) + 1)
            self.assertEqual(cell.fill.fgColor.rgb[-6:], import_templates.PRIMARY)
            self.assertTrue(cell.comment.text.startswith("Wajib."))
        csv_text = self.client.get(reverse("merchant-import-template", args=["suppliers"]) + "?format=csv")
        self.assertTrue(csv_text.content.decode("utf-8-sig").startswith("kode_supplier,nama,"))
        self.assertEqual(self.client.get(reverse("merchant-import-template", args=["nope"])).status_code, 404)

    def test_the_contoh_rows_read_as_each_template_promises(self):
        rows = supplier_import.parse(_rows(as_upload(self.download("suppliers"))))
        self.assertEqual(supplier_import.import_suppliers(self.store, rows), (2, 0))
        page = self.client.post(reverse("merchant-customer-import"), {"file": as_upload(self.download("customers"))})
        shown = page.context["import_rows"]                                # checked on screen first, then saved
        self.assertEqual([r["status"] for r in shown["results"]], ["baru", "baru"])
        self.client.post(reverse("merchant-customer-import"), {"action": "save", "file_name": "contoh.xlsx",
            "rows": SimpleUploadedFile("rows.json", json.dumps(shown["rows"]).encode())})
        self.assertTrue(Customer.objects.filter(store=self.store, customer_code="C-0002", credit_limit=5_000_000)
            .exists())
        text, _notes = bill_import.rows_from_file(as_upload(self.download("bills")))
        self.assertEqual(len(text.splitlines()), 3)
        text, _notes = sheet_import.receipt_rows(as_upload(self.download("receipts")))
        self.assertIn("INV/2026/0003", text)
        self.client.post(reverse("merchant-product-import"),
            {"file": as_upload(self.download("products")), "key": "sku", "action": "import"})
        shoe = Product.objects.get(store=self.store, sku="M2601")
        self.assertEqual(sorted(shoe.variants.values_list("sku", "stock")),
            [("M2601-BLK-41", 10), ("M2601-BLK-42", 8), ("M2601-WHT-41", 5)])
        accounts = trial_balance.parse(as_upload(self.download("trial_balance")))
        self.assertEqual(len(accounts), 7)
        self.assertEqual(sum(row.balance for row in accounts), 0)          # the example balances
        self.assertEqual(len(opening_stock.rows_from_file(as_upload(self.download("opening_stock")))), 3)
        cash = cash_import.rows_from_file(as_upload(self.download("cash_book")))
        self.assertEqual([(r[3], r[4]) for r in cash], [("", "4500000"), ("1250000", ""), ("", "1000000")])

    def test_the_paste_templates_paste_with_their_titles(self):
        for key, party in (("opening_ar", "pelanggan"), ("opening_ap", "supplier")):
            book = self.download(key)
            # what a copy from Excel gives: the titles and the rows, tab-separated
            copied = "\n".join("\t".join("" if v is None else str(v) for v in row)
                for row in book["Contoh"].iter_rows(values_only=True))
            parsed = opening_paste.parse(copied, party=party)
            self.assertTrue(parsed and not any(row.error for row in parsed), key)
            self.assertEqual(len(parsed), book["Contoh"].max_row - 1)

    def test_the_import_pages_name_no_other_product_and_offer_our_templates(self):
        hub = self.client.get(reverse("merchant-import-hub"))
        self.assertNotContains(hub, "Accurate")
        self.assertContains(hub, f"Template {settings.PLATFORM_NAME}")
        for key in ("trial_balance", "opening_stock", "opening_ar", "opening_ap", "cash_book"):
            self.assertContains(hub, reverse("merchant-import-template", args=[key]))
        for name in ("merchant-opening-trial-balance", "merchant-opening-stock", "merchant-opening-invoices",
                     "merchant-opening-bills", "merchant-cash-import", "merchant-supplier-import",
                     "merchant-bill-import", "merchant-customer-import", "merchant-receipt-import",
                     "merchant-product-import", "merchant-invoice-batch", "merchant-opening-balances"):
            page = self.client.get(reverse(name))
            self.assertEqual(page.status_code, 200, name)
            self.assertNotContains(page, "Accurate", msg_prefix=name)


def _rows(upload):
    from apps.shops.tabular import read_rows
    return read_rows(upload)[1]
