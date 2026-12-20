"""Baca tagihan otomatis (accounting/document_reader.py) and its credits (billing/credits.py).

Textract is never called: ``_client`` is replaced by a stub that answers AnalyzeExpense with a printed Indonesian
supplier invoice (PT Kain Jaya, NPWP, 2 lines, PPN 11%)."""
import datetime as dt
import io
from decimal import Decimal
from unittest import mock

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase
from PIL import Image

from apps.accounting import document_reader
from apps.accounting.models import Attachment, Bill, DocumentScan, Supplier
from apps.api import keys
from apps.billing import credits
from apps.billing.models import CreditEntry, Plan, Subscription
from apps.catalog.models import InventoryLevel, Product
from apps.shops.models import AuditImmutable
from apps.shops.provisioning import install


def F(kind, value, label="", confidence=97.0):
    return {"Type": {"Text": kind}, "LabelDetection": {"Text": label} if label else None,
        "ValueDetection": {"Text": value, "Confidence": confidence}, "PageNumber": 1}


def L(**fields):
    names = {"item": "ITEM", "code": "PRODUCT_CODE", "qty": "QUANTITY", "unit": "UNIT_PRICE", "total": "PRICE"}
    return {"LineItemExpenseFields": [F(names[k], v) for k, v in fields.items()]}


INVOICE = {"ExpenseDocuments": [{"ExpenseIndex": 1, "SummaryFields": [
    F("VENDOR_NAME", "PT Kain Jaya"),
    F("OTHER", "01.234.567.8-901.000", "NPWP"),
    F("VENDOR_ADDRESS", "Jl. Tekstil 5, Bandung"),
    F("INVOICE_RECEIPT_ID", "INV/KJ/1207"),
    F("INVOICE_RECEIPT_DATE", "12 Des 2026"),
    F("OTHER", "11/01/2027", "Jatuh Tempo"),
    F("SUBTOTAL", "Rp 1.300.000,00"),
    F("OTHER", "Rp 143.000", "PPN 11%"),
    F("TOTAL", "Rp 1.443.000"),
], "LineItemGroups": [{"LineItemGroupIndex": 1, "LineItems": [
    L(item="Kain katun hitam", code="KT-01", qty="10", unit="100.000", total="1.000.000"),
    L(item="Ongkos kirim", total="300.000"),
]}]}]}


class FakeTextract:
    def __init__(self, reply=None, error=None):
        self.reply, self.error, self.calls = reply or INVOICE, error, 0

    def analyze_expense(self, Document):
        self.calls += 1
        assert Document["Bytes"]
        if self.error:
            raise self.error
        return self.reply


def png(color="white"):
    buffer = io.BytesIO()
    Image.new("RGB", (60, 40), color).save(buffer, "PNG")
    return buffer.getvalue()


def pdf(pages):
    from pypdf import PdfWriter
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=200, height=200)
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


def upload(data=None, name="tagihan.png"):
    return SimpleUploadedFile(name, data if data is not None else png(), content_type="image/png")


class Base(TestCase):
    def setUp(self):
        done = install(store_name="PT Baca", slug="pt-baca", owner_name="Pemilik", owner_phone="081200000091")
        self.store, self.owner = done["store"], done["owner"]
        Product.objects.create(store=self.store, name="Kain katun hitam", slug="kain", sku="KT-01", price=150000,
            cost_price=95000)
        self.fake = FakeTextract()
        patcher = mock.patch.object(document_reader, "_client", lambda: self.fake)
        patcher.start()
        self.addCleanup(patcher.stop)


class NormaliseTests(Base):
    def test_an_indonesian_invoice_reads_into_plain_fields(self):
        result = document_reader.normalise([dict(INVOICE["ExpenseDocuments"][0], _page=1)])
        self.assertEqual(result["supplier_name"], "PT Kain Jaya")
        self.assertEqual(result["supplier_npwp"], "012345678901000")
        self.assertEqual(result["number"], "INV/KJ/1207")
        self.assertEqual(result["date"], "2026-12-12")
        self.assertEqual(result["due_date"], "2027-01-11")
        self.assertEqual((result["subtotal"], result["tax"], result["total"]), ("1300000.00", "143000", "1443000"))
        self.assertEqual(result["lines"][0], {"description": "Kain katun hitam", "code": "KT-01", "qty": "10",
            "unit_price": "100000", "total": "1000000"})
        self.assertEqual(result["lines"][1]["qty"], "1")
        self.assertEqual(result["lines"][1]["unit_price"], "300000.00")
        self.assertTrue(any(f["label"] == "NPWP" for f in result["fields"]))

    def test_dates_as_printed(self):
        for text, want in (("20/12/2026", dt.date(2026, 12, 20)), ("20-12-26", dt.date(2026, 12, 20)),
                ("2026-12-20", dt.date(2026, 12, 20)), ("Dec 20, 2026", dt.date(2026, 12, 20)),
                ("20 Desember 2026", dt.date(2026, 12, 20)), ("31/02/2026", None), ("besok", None)):
            self.assertEqual(document_reader.read_date(text), want, text)


class CreditTests(Base):
    def test_one_credit_per_page_and_the_same_file_is_free_the_second_time(self):
        credits.add(self.store, 5, reference="TRF-1", actor=self.owner)
        scan = document_reader.read(self.store, upload(pdf(3), "tiga.pdf"), actor=self.owner)
        self.assertEqual((scan.pages, scan.credits, self.fake.calls), (3, 3, 3))
        self.assertEqual(credits.balance(self.store), 2)
        again = document_reader.read(self.store, upload(pdf(3), "tiga lagi.pdf"), actor=self.owner)
        self.assertEqual(again.pk, scan.pk)
        self.assertEqual((credits.balance(self.store), self.fake.calls), (2, 3))

    def test_no_credit_no_read_and_a_failed_read_gives_the_credit_back(self):
        with self.assertRaises(credits.NoCredit):
            document_reader.read(self.store, upload(), actor=self.owner)
        self.assertEqual(self.fake.calls, 0)
        credits.add(self.store, 1, kind="grant", actor=self.owner)
        from botocore.exceptions import ClientError
        self.fake.error = ClientError({"Error": {"Code": "UnsupportedDocumentException"}}, "AnalyzeExpense")
        with self.assertRaises(document_reader.ReaderError):
            document_reader.read(self.store, upload(png("gray")), actor=self.owner)
        self.assertEqual(credits.balance(self.store), 1)
        self.assertEqual(DocumentScan.objects.get().status, "failed")
        self.fake.error = None
        self.fake.reply = {"ExpenseDocuments": [{"SummaryFields": [], "LineItemGroups": []}]}
        with self.assertRaises(document_reader.ReaderError):
            document_reader.read(self.store, upload(png("blue")), actor=self.owner)
        self.assertEqual(credits.balance(self.store), 1)

    def test_the_plan_allowance_comes_monthly_and_lapses_but_bought_credits_stay(self):
        plan = Plan.objects.create(code="ocr", name="OCR", document_credits_monthly=10)
        Subscription.objects.update_or_create(store=self.store, defaults={"plan": plan})
        self.assertEqual(credits.balance(self.store), 10)
        credits.add(self.store, 4, reference="TRF-2")
        credits.charge(self.store, 3)
        self.assertEqual(credits.balance(self.store), 11)
        with mock.patch("apps.billing.credits._month", return_value="2099-01"):
            credits.ensure_monthly(self.store)
        expired = CreditEntry.objects.get(store=self.store, kind="expire")
        self.assertEqual(expired.amount, -7)            # 10 granted, 3 used: 7 lapse
        self.assertEqual(credits.balance(self.store), 4 + 10)  # bought 4 stay, next month's 10
        with self.assertRaises(AuditImmutable):
            expired.delete()

    def test_a_purchase_needs_a_reference_and_an_amount(self):
        with self.assertRaises(credits.CreditError):
            credits.add(self.store, 10, reference="")
        with self.assertRaises(credits.CreditError):
            credits.add(self.store, 0, reference="TRF")


class PageTests(Base):
    def setUp(self):
        super().setUp()
        self.web = Client()
        self.web.force_login(self.owner)

    def test_upload_check_and_make_the_bill(self):
        page = self.web.get("/books/accounting/baca-tagihan/")
        self.assertContains(page, "Kredit baca dokumen habis")
        credits.add(self.store, 3, reference="TRF-3")
        reply = self.web.post("/books/accounting/baca-tagihan/", {"file": upload()})
        scan = DocumentScan.objects.get(store=self.store)
        self.assertRedirects(reply, f"/books/accounting/baca-tagihan/{scan.pk}/", fetch_redirect_response=False)
        review = self.web.get(f"/books/accounting/baca-tagihan/{scan.pk}/")
        self.assertContains(review, "PT Kain Jaya")
        self.assertContains(review, 'value="KT-01"')
        start = review.context["start"]
        rows = start["rows"]
        reply = self.web.post(f"/books/accounting/baca-tagihan/{scan.pk}/", {
            "idem": "k1", "supplier": start["supplier_name"], "number": start["number"], "date": start["date"],
            "due_date": start["due_date"], "tax": start["tax"], "category": "6700", "receive": "1",
            "sku": [r["sku"] for r in rows], "description": [r["description"] for r in rows],
            "qty": [r["qty"] for r in rows], "price": [r["price"] for r in rows]})
        bill = Bill.objects.get(store=self.store)
        self.assertRedirects(reply, f"/books/accounting/bills/{bill.pk}/", fetch_redirect_response=False)
        self.assertEqual(bill.number, "INV/KJ/1207")
        self.assertEqual(bill.bill_date, dt.date(2026, 12, 12))
        self.assertEqual(bill.due_date, dt.date(2027, 1, 11))
        self.assertEqual((bill.subtotal, bill.tax, bill.total), (Decimal(1300000), Decimal(143000),
            Decimal(1443000)))
        self.assertEqual(Supplier.objects.get(store=self.store).npwp, "012345678901000")
        self.assertTrue(Attachment.objects.filter(store=self.store, kind="bill", object_id=str(bill.pk)).exists())
        self.assertEqual(sum(level.on_hand for level in InventoryLevel.objects.filter(product__sku="KT-01")), 10)
        scan.refresh_from_db()
        self.assertEqual((scan.status, scan.bill_id), ("billed", bill.pk))
        again = self.web.post(f"/books/accounting/baca-tagihan/{scan.pk}/", {"idem": "k2", "supplier": "X",
            "sku": ["KT-01"], "description": [""], "qty": ["1"], "price": ["1"]})
        self.assertEqual(Bill.objects.filter(store=self.store).count(), 1)
        self.assertEqual(again.status_code, 200)

    def test_another_company_cannot_open_a_scan(self):
        credits.add(self.store, 1, reference="TRF-4")
        scan = document_reader.read(self.store, upload(), actor=self.owner)
        other = install(store_name="PT Lain", slug="pt-lain-ocr", owner_name="Lain", owner_phone="081200000092")
        web = Client()
        web.force_login(other["owner"])
        self.assertEqual(web.get(f"/books/accounting/baca-tagihan/{scan.pk}/").status_code, 404)


class ApiTests(Base):
    def setUp(self):
        super().setUp()
        keys.set_access(self.store, True)
        self.key, raw = keys.create_key(self.store, "Scanner", self.owner, scopes=["dokumen", "pembelian"])
        self.api = Client(HTTP_AUTHORIZATION=f"Bearer {raw}")

    def test_read_through_the_api_with_credits(self):
        reply = self.api.post("/books/api/v1/documents/read/", {"file": upload()})
        self.assertEqual(reply.status_code, 402)
        credits.add(self.store, 2, reference="TRF-5")
        self.assertEqual(self.api.get("/books/api/v1/credits/").json()["balance"], 2)
        reply = self.api.post("/books/api/v1/documents/read/", {"file": upload()})
        self.assertEqual(reply.status_code, 201)
        body = reply.json()
        self.assertEqual(body["result"]["supplier_npwp"], "012345678901000")
        self.assertEqual(body["result"]["total"], "1443000")
        self.assertEqual(self.api.post("/books/api/v1/documents/read/", {"file": upload()}).status_code, 200)
        self.assertEqual(self.api.get("/books/api/v1/credits/").json()["balance"], 1)
        listed = self.api.get("/books/api/v1/documents/").json()
        self.assertEqual(listed["count"], 1)
        self.assertEqual(DocumentScan.objects.get().source, "api")
        bad = self.api.post("/books/api/v1/documents/read/", {"file": SimpleUploadedFile("x.txt", b"hi")})
        self.assertEqual(bad.status_code, 400)

    def test_a_key_without_the_document_group_is_refused(self):
        _key, raw = keys.create_key(self.store, "Laporan", self.owner, scopes=["katalog"])
        api = Client(HTTP_AUTHORIZATION=f"Bearer {raw}")
        self.assertEqual(api.post("/books/api/v1/documents/read/", {"file": upload()}).status_code, 403)
        self.assertEqual(api.get("/books/api/v1/credits/").status_code, 403)


class KonsolTests(Base):
    def test_the_platform_owner_adds_credits(self):
        boss = User.objects.create_superuser("boss", "boss@example.invalid", "pw-12345678")
        web = Client()
        web.force_login(boss)
        page = web.get(f"/platform/companies/{self.store.pk}/")
        self.assertContains(page, "Kredit baca dokumen")
        web.post(f"/platform/companies/{self.store.pk}/", {"section": "credits", "kind": "purchase",
            "amount": "100", "reference": "TRF-KONSOL", "note": "Paket 100"})
        self.assertEqual(credits.balance(self.store), 100)
        self.assertTrue(self.store.audit_logs.filter(action="credits.added").exists())
