"""Baca tagihan otomatis (accounting/document_reader.py) and its credits (billing/credits.py).

Textract is never called: ``_client`` is replaced by a stub that answers AnalyzeExpense with a printed Indonesian
supplier invoice (PT Kain Jaya, NPWP, 2 lines, PPN 11%)."""
import datetime as dt
import io
import time
from decimal import Decimal
from unittest import mock

from django.contrib.auth.models import User
from django.core import mail
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase
from PIL import Image

from apps.accounting import document_reader
from apps.accounting.models import (
    Attachment,
    Bill,
    DocumentScan,
    GoodsReceipt,
    ScanLineMemory,
    Supplier,
)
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


def _picture(color="white", mark=0):
    from PIL import ImageDraw
    image = Image.new("RGB", (60, 40), color)
    ImageDraw.Draw(image).rectangle((5 + mark, 5, 30 + mark, 20), fill="black")   # "print" on the page
    return image


def png(color="white", mark=0):
    buffer = io.BytesIO()
    _picture(color, mark).save(buffer, "PNG")
    return buffer.getvalue()


def pdf(pages, blank_after=0, mark=0):
    """A scanned PDF of ``pages`` printed pages (pictures), then ``blank_after`` empty pages."""
    from pypdf import PdfReader, PdfWriter
    buffer = io.BytesIO()
    first, *rest = [_picture(mark=mark + n) for n in range(pages)]
    made = time.gmtime(0)     # else two copies made in different seconds are different files
    first.save(buffer, "PDF", save_all=True, append_images=rest, creationDate=made, modDate=made)
    if not blank_after:
        return buffer.getvalue()
    writer = PdfWriter(clone_from=PdfReader(io.BytesIO(buffer.getvalue())))
    for _ in range(blank_after):
        writer.add_blank_page(width=200, height=200)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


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


class SavingTests(Base):
    """Credits are only spent on pages that hold an invoice."""

    def test_blank_and_unchosen_pages_cost_nothing(self):
        credits.add(self.store, 10, reference="TRF-6")
        scan = document_reader.read(self.store, upload(pdf(2, blank_after=1), "dua.pdf"), actor=self.owner)
        self.assertEqual((scan.pages, scan.credits, self.fake.calls), (2, 2, 2))
        self.assertEqual(scan.result["pages"], {"read": [1, 2], "blank": [3], "of": 3})
        first = document_reader.read(self.store, upload(pdf(3, mark=9), "tiga.pdf"), actor=self.owner, pick="1")
        self.assertEqual((first.pages, credits.balance(self.store)), (1, 7))
        same = document_reader.read(self.store, upload(pdf(3, mark=9), "tiga.pdf"), actor=self.owner, pick="1")
        self.assertEqual((same.pk, credits.balance(self.store)), (first.pk, 7))
        other = document_reader.read(self.store, upload(pdf(3, mark=9), "tiga.pdf"), actor=self.owner, pick="2-3")
        self.assertNotEqual(other.pk, first.pk)
        self.assertEqual((other.pages, credits.balance(self.store)), (2, 5))
        for bad in ("4", "a", "3-1"):
            with self.assertRaises(document_reader.ReaderError):
                document_reader.read(self.store, upload(pdf(3, mark=9), "tiga.pdf"), pick=bad)
        calls = self.fake.calls
        with self.assertRaises(document_reader.ReaderError):   # an empty photo is refused before any charge
            document_reader.read(self.store, upload(self._plain_png()), actor=self.owner)
        self.assertEqual((self.fake.calls, credits.balance(self.store)), (calls, 5))

    @staticmethod
    def _plain_png():
        buffer = io.BytesIO()
        Image.new("RGB", (60, 40), "white").save(buffer, "PNG")
        return buffer.getvalue()

    def test_running_low_tells_the_owner_once_a_month(self):
        self.owner.email = "pemilik@example.invalid"
        self.owner.save()
        credits.add(self.store, 6, reference="TRF-7")
        with self.captureOnCommitCallbacks(execute=True):
            document_reader.read(self.store, upload(png(mark=1)), actor=self.owner)    # 5 left: not below
        self.assertEqual(len(mail.outbox), 0)
        with self.captureOnCommitCallbacks(execute=True):
            document_reader.read(self.store, upload(png(mark=2)), actor=self.owner)    # 4 left
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("tinggal 4", mail.outbox[0].subject)
        credits.add(self.store, 10, reference="TRF-8")
        with self.captureOnCommitCallbacks(execute=True):
            for mark in (3, 4, 5, 6, 7, 8, 9, 10, 11, 12):
                document_reader.read(self.store, upload(png(mark=mark)), actor=self.owner)
        self.assertEqual(len(mail.outbox), 1)                                          # once this month


class SupplierTests(Base):
    """What a person checked on one invoice helps the next: remembered lines, duplicates, goods receipts."""

    def setUp(self):
        super().setUp()
        credits.add(self.store, 20, reference="TRF-9")
        self.web = Client()
        self.web.force_login(self.owner)

    def _make(self, scan, start, **extra):
        rows = start["rows"]
        data = {"idem": f"k-{scan.pk}-{len(extra)}", "supplier": start["supplier_name"], "number": start["number"],
            "date": start["date"], "due_date": start["due_date"], "tax": start["tax"], "category": "6700",
            "receive": "1", "sku": [r["sku"] for r in rows], "description": [r["description"] for r in rows],
            "qty": [r["qty"] for r in rows], "price": [r["price"] for r in rows]}
        data.update(extra)
        return self.web.post(f"/books/accounting/baca-tagihan/{scan.pk}/", data)

    def test_a_line_matched_by_hand_is_filled_on_the_next_invoice(self):
        nameless = {"ExpenseDocuments": [dict(INVOICE["ExpenseDocuments"][0], LineItemGroups=[{"LineItems": [
            L(item="KTN HITAM 30S /METER", qty="10", unit="100.000", total="1.000.000")]}])]}
        self.fake.reply = nameless
        scan = document_reader.read(self.store, upload(png(mark=1)), actor=self.owner)
        start = document_reader.suggest(self.store, scan)
        self.assertEqual(start["rows"][0]["sku"], "")
        start["rows"][0]["sku"] = "KT-01"                         # the person picks the SKU
        self._make(scan, start)
        self.assertEqual(ScanLineMemory.objects.get().text_key, "ktn hitam 30s meter")
        nameless["ExpenseDocuments"][0]["SummaryFields"] = [f for f in INVOICE["ExpenseDocuments"][0]["SummaryFields"]
            if f["Type"]["Text"] != "INVOICE_RECEIPT_ID"] + [F("INVOICE_RECEIPT_ID", "INV/KJ/1300")]
        nxt = document_reader.read(self.store, upload(png(mark=2)), actor=self.owner)
        row = document_reader.suggest(self.store, nxt)["rows"][0]
        self.assertEqual((row["sku"], row["remembered"]), ("KT-01", True))
        self.assertContains(self.web.get(f"/books/accounting/baca-tagihan/{nxt.pk}/"), "diingat dari tagihan lalu")

    def test_the_same_supplier_number_is_flagged_before_it_is_entered_twice(self):
        scan = document_reader.read(self.store, upload(png(mark=1)), actor=self.owner)
        self._make(scan, document_reader.suggest(self.store, scan))
        bill = Bill.objects.get(store=self.store)
        again = document_reader.read(self.store, upload(png(mark=2)), actor=self.owner)   # a second photo of it
        self.assertEqual(document_reader.suggest(self.store, again)["duplicate"], bill)
        self.assertContains(self.web.get(f"/books/accounting/baca-tagihan/{again.pk}/"), "Mungkin sudah dicatat")

    def test_an_invoice_for_goods_already_received_bills_the_receipt(self):
        from apps.accounting.receipts import create_receipt
        supplier = Supplier.objects.create(store=self.store, name="PT Kain Jaya")
        receipt = create_receipt(self.store, supplier=supplier, number="SJ-77", received_on=dt.date(2026, 12, 10),
            lines=[{"sku": "KT-01", "qty": 10, "unit_cost": Decimal(95000)}], actor=self.owner)
        stock = sum(level.on_hand for level in InventoryLevel.objects.filter(product__sku="KT-01"))
        scan = document_reader.read(self.store, upload(png(mark=1)), actor=self.owner)
        start = document_reader.suggest(self.store, scan)
        found = start["receipts"][0]
        self.assertEqual((found["receipt"], found["matched"]), (receipt, 1))
        self.assertTrue(found["lines"][0]["price_differs"])         # received at 95.000, invoiced at 100.000
        page = self.web.get(f"/books/accounting/baca-tagihan/{scan.pk}/")
        self.assertContains(page, "Buat tagihan untuk penerimaan ini")
        reply = self._make(scan, start, receipt=str(receipt.pk))
        bill = Bill.objects.get(store=self.store)
        self.assertRedirects(reply, f"/books/accounting/bills/{bill.pk}/", fetch_redirect_response=False)
        receipt.refresh_from_db()
        self.assertEqual(receipt.bill, bill)
        self.assertEqual((bill.subtotal, bill.tax), (Decimal(1000000), Decimal(143000)))   # the units received
        self.assertEqual(sum(level.on_hand for level in InventoryLevel.objects.filter(product__sku="KT-01")), stock)
        self.assertTrue(Attachment.objects.filter(store=self.store, kind="bill", object_id=str(bill.pk)).exists())
        self.assertFalse(GoodsReceipt.objects.filter(store=self.store, bill__isnull=True).exists())
