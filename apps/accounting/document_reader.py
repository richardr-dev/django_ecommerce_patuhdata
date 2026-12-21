"""Baca tagihan otomatis: a supplier invoice or receipt (photo or PDF) read by OCR into a draft bill.

The engine is AWS Textract AnalyzeExpense (``_textract_pages``): it returns the summary fields (supplier, number,
dates, subtotal, PPN, total) and the line items of each page. ``normalise`` turns that into one plain dict,
reading Indonesian labels (NPWP, No. Faktur, Jatuh tempo, PPN, Jumlah) and both number locales. Each page costs
one credit (``billing/credits.py``), taken before the call and given back when the read fails; the same file
read again in the same company returns the earlier result for free.

Nothing is booked by reading. ``suggest`` matches the supplier and the lines to the books for a person to check,
and ``make_bill`` turns the checked rows into a bill through ``bill_import`` (the same path as Impor tagihan),
with the scanned file attached to it.
"""
import hashlib
import io
import re
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from django.core.files.base import ContentFile
from django.db import transaction

from apps.billing import credits
from apps.shops.audit import log as audit_log

from .models import Attachment, DocumentScan, ScanLineMemory, Supplier

MAX_BYTES = 10 * 1024 * 1024
MAX_PAGES = 10
TYPES = {"pdf": "application/pdf", "jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png",
    "webp": "image/webp"}
ENGINE = "textract-expense"
ZERO = Decimal(0)


class ReaderError(ValueError):
    pass


# ---------------------------------------------------------------- file checks

def _bytes(upload):
    if upload is None:
        raise ReaderError("Pilih foto atau PDF tagihan.")
    if upload.size > MAX_BYTES:
        raise ReaderError("File terlalu besar (maksimal 10 MB).")
    extension = upload.name.rsplit(".", 1)[-1].lower() if "." in upload.name else ""
    if extension not in TYPES:
        raise ReaderError("Unggah PDF atau foto (JPG, PNG, WebP).")
    upload.seek(0)
    data = upload.read()
    upload.seek(0)
    return extension, data


def parse_pick(text, count):
    """The pages a person chose ("1", "1-2,4"), sorted; ``None`` when left empty (every page)."""
    text = (text or "").strip()
    if not text:
        return None
    chosen = set()
    for part in re.split(r"[,;\s]+", text):
        if not part:
            continue
        found = re.fullmatch(r"(\d{1,3})(?:-(\d{1,3}))?", part)
        if not found:
            raise ReaderError("Tulis halaman seperti 1 atau 1-2,4.")
        first, last = int(found[1]), int(found[2] or found[1])
        if first < 1 or last < first:
            raise ReaderError("Tulis halaman seperti 1 atau 1-2,4.")
        chosen.update(range(first, last + 1))
    pages = sorted(chosen)
    if pages[-1] > count:
        raise ReaderError(f"Dokumen ini hanya {count} halaman.")
    return pages


def _blank_pdf_page(page):
    """A page with no text and no picture (the empty back of a scan, a separator): never sent to the reader."""
    try:
        if (page.extract_text() or "").strip():
            return False
        resources = page.get("/Resources")
        resources = resources.get_object() if resources is not None else {}
        xobjects = resources.get("/XObject") if resources else None
        xobjects = xobjects.get_object() if xobjects is not None else None
        return not xobjects
    except Exception:  # noqa: BLE001 - an odd page is read rather than skipped
        return False


def split_pages(extension, data, pick=""):
    """``(pages, info)``: ``pages`` = ``[(bytes, kind)]`` one per page to read, each in a format Textract takes
    (single-page PDF, PNG or JPEG); ``info`` says which page numbers are read and which were skipped as blank.
    Only the chosen pages (``pick``, PDF only) are read, and a blank PDF page never costs a credit."""
    if extension == "pdf":
        if not data.startswith(b"%PDF"):
            raise ReaderError("File ini bukan PDF yang valid.")
        from pypdf import PdfReader, PdfWriter
        from pypdf.errors import PdfReadError
        try:
            reader = PdfReader(io.BytesIO(data))
            count = len(reader.pages)
        except (PdfReadError, ValueError, OSError):
            raise ReaderError("PDF ini tidak bisa dibuka (rusak atau dikunci kata sandi).") from None
        if count == 0:
            raise ReaderError("PDF ini kosong.")
        chosen = parse_pick(pick, count) or list(range(1, count + 1))
        read, blank = [], []
        for number in chosen:
            (blank if _blank_pdf_page(reader.pages[number - 1]) else read).append(number)
        if not read:
            raise ReaderError("Halaman yang dipilih kosong; tidak ada yang dibaca.")
        if len(read) > MAX_PAGES:
            raise ReaderError(f"Paling banyak {MAX_PAGES} halaman per dokumen; pilih halamannya atau pisahkan "
                "PDF-nya.")
        info = {"read": read, "blank": blank, "of": count}
        if read == [1] and count == 1:
            return [(data, "pdf")], info
        out = []
        for number in read:
            writer = PdfWriter()
            writer.add_page(reader.pages[number - 1])
            buffer = io.BytesIO()
            writer.write(buffer)
            out.append((buffer.getvalue(), "pdf"))
        return out, info
    from PIL import Image, UnidentifiedImageError
    try:
        image = Image.open(io.BytesIO(data))
        image.verify()
        image = Image.open(io.BytesIO(data))
    except (UnidentifiedImageError, OSError, SyntaxError):
        raise ReaderError("File ini bukan foto yang valid.") from None
    low, high = image.convert("L").getextrema()
    if high - low < 12:
        raise ReaderError("Foto ini tampak kosong. Foto ulang tagihannya.")
    info = {"read": [1], "blank": [], "of": 1}
    if image.format in ("JPEG", "PNG"):
        return [(data, image.format.lower())], info
    buffer = io.BytesIO()
    image.convert("RGB").save(buffer, "PNG")
    return [(buffer.getvalue(), "png")], info


def pages_of(extension, data, pick=""):
    """``[(bytes, kind)]``: the pages ``split_pages`` would send to the reader."""
    return split_pages(extension, data, pick)[0]


# ---------------------------------------------------------------- engine

def _client():
    import boto3

    from apps.channels.partner_keys import textract
    keys = textract()
    extra = {"aws_access_key_id": keys.access_key, "aws_secret_access_key": keys.secret} if keys.access_key else {}
    return boto3.client("textract", region_name=keys.region, **extra)


def _textract_pages(pages):
    """Textract's ``ExpenseDocuments`` for every page, in order. Raises ``ReaderError`` on any failure."""
    from botocore.exceptions import BotoCoreError, ClientError
    try:
        client = _client()
        documents = []
        for number, (data, _kind) in enumerate(pages, start=1):
            reply = client.analyze_expense(Document={"Bytes": data})
            for document in reply.get("ExpenseDocuments", []):
                document["_page"] = number
                documents.append(document)
        return documents
    except ClientError as error:
        code = error.response.get("Error", {}).get("Code", "")
        if code in ("UnsupportedDocumentException", "BadDocumentException", "InvalidParameterException"):
            raise ReaderError("Dokumen ini tidak bisa dibaca. Foto ulang lebih terang dan tegak, atau unggah PDF.") \
                from None
        if code in ("AccessDeniedException", "UnrecognizedClientException", "InvalidSignatureException"):
            raise ReaderError("Layanan baca dokumen belum disiapkan oleh pengelola platform.") from None
        raise ReaderError("Layanan baca dokumen sedang sibuk. Coba lagi sebentar lagi.") from None
    except BotoCoreError:
        raise ReaderError("Layanan baca dokumen belum disiapkan atau tidak bisa dihubungi.") from None


# ---------------------------------------------------------------- normalising

MONTHS = {"jan": 1, "januari": 1, "january": 1, "feb": 2, "februari": 2, "february": 2, "peb": 2, "mar": 3,
    "maret": 3, "march": 3, "apr": 4, "april": 4, "mei": 5, "may": 5, "jun": 6, "juni": 6, "june": 6, "jul": 7,
    "juli": 7, "july": 7, "agu": 8, "agt": 8, "agustus": 8, "aug": 8, "august": 8, "sep": 9, "sept": 9,
    "september": 9, "okt": 10, "oktober": 10, "oct": 10, "october": 10, "nov": 11, "nopember": 11, "november": 11,
    "des": 12, "desember": 12, "dec": 12, "december": 12}


def read_date(text):
    """A date as printed on an Indonesian invoice: 20/12/2026, 20-12-26, 2026-12-20, 20 Des 2026, Dec 20, 2026.
    Day before month; None when unreadable."""
    text = (text or "").strip().lower().replace(",", " ")
    if not text:
        return None
    found = re.search(r"(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})", text)
    if found:
        year, month, day = (int(x) for x in found.groups())
    else:
        found = re.search(r"(\d{1,2})[-/. ](\d{1,2})[-/. ](\d{2,4})", text)
        if found:
            day, month, year = (int(x) for x in found.groups())
        else:
            words = re.findall(r"[a-z]+|\d+", text)
            month = next((MONTHS[w] for w in words if w in MONTHS), None)
            numbers = [int(w) for w in words if w.isdigit()]
            year = next((n for n in numbers if n > 31), None)
            day = next((n for n in numbers if 1 <= n <= 31), None)
            if not (month and year and day):
                return None
    if year < 100:
        year += 2000
    try:
        return date(year, month, day)
    except ValueError:
        return None


def read_amount(text):
    """Rupiah from OCR text ("Rp 1.250.000,00", "IDR 15,000"); None when there is no number."""
    from apps.channels.parsing import ChannelImportError, parse_amount
    cleaned = re.sub(r"[^\d.,\-]", "", str(text or ""))
    if not re.search(r"\d", cleaned):
        return None
    try:
        return abs(parse_amount(cleaned))
    except ChannelImportError:
        return None


# Textract's own field types, then Indonesian printed labels (checked on the label text of OTHER fields).
TYPE_KEYS = {"VENDOR_NAME": "supplier_name", "NAME": "supplier_name", "VENDOR_ADDRESS": "supplier_address",
    "VENDOR_PHONE": "supplier_phone", "INVOICE_RECEIPT_ID": "number", "INVOICE_RECEIPT_DATE": "date",
    "DUE_DATE": "due_date", "SUBTOTAL": "subtotal", "TAX": "tax", "TOTAL": "total", "AMOUNT_DUE": "total",
    "DISCOUNT": "discount", "TAX_PAYER_ID": "supplier_npwp", "VENDOR_VAT_NUMBER": "supplier_npwp"}
LABEL_KEYS = [("npwp", "supplier_npwp"), ("jatuh tempo", "due_date"), ("due date", "due_date"),
    ("no. faktur", "number"), ("no faktur", "number"), ("nomor faktur", "number"), ("no. invoice", "number"),
    ("no invoice", "number"), ("nomor invoice", "number"), ("no. nota", "number"), ("no nota", "number"),
    ("ppn", "tax"), ("pajak", "tax"), ("diskon", "discount"), ("potongan", "discount"), ("sub total", "subtotal"),
    ("subtotal", "subtotal"), ("grand total", "total"), ("total bayar", "total"), ("total tagihan", "total"),
    ("tanggal", "date"), ("tgl", "date")]
LINE_KEYS = {"ITEM": "description", "DESCRIPTION": "description", "PRODUCT_CODE": "code", "QUANTITY": "qty",
    "UNIT_PRICE": "unit_price", "PRICE": "total"}
AMOUNTS = ("subtotal", "tax", "total", "discount")


def _text(field, part):
    return ((field.get(part) or {}).get("Text") or "").strip()


def _key_of(field):
    kind = ((field.get("Type") or {}).get("Text") or "").upper()
    if kind in TYPE_KEYS:
        return TYPE_KEYS[kind]
    label = _text(field, "LabelDetection").lower()
    return next((key for word, key in LABEL_KEYS if word in label), None)


def normalise(documents):
    """One plain dict from Textract's expense documents (every page): supplier, number, dates, amounts as
    strings, ``lines`` and ``fields`` (every label → value read, for the person checking it)."""
    out = {"supplier_name": "", "supplier_npwp": "", "supplier_address": "", "supplier_phone": "", "number": "",
        "date": "", "due_date": "", "subtotal": "", "tax": "", "total": "", "discount": "", "lines": [],
        "fields": [], "confidence": {}}
    for document in documents:
        for field in document.get("SummaryFields", []):
            value = _text(field, "ValueDetection")
            if not value:
                continue
            label = _text(field, "LabelDetection") or ((field.get("Type") or {}).get("Text") or "")
            out["fields"].append({"label": label[:80], "value": value[:200], "page": document.get("_page", 1)})
            key = _key_of(field)
            if key is None or out[key]:
                continue
            if key in AMOUNTS:
                amount = read_amount(value)
                if amount is None:
                    continue
                value = str(amount)
            elif key in ("date", "due_date"):
                day = read_date(value)
                if day is None:
                    continue
                value = day.isoformat()
            elif key == "supplier_npwp":
                digits = re.sub(r"\D", "", value)
                if len(digits) not in (15, 16):
                    continue
                value = digits
            out[key] = value[:200]
            out["confidence"][key] = round((field.get("ValueDetection") or {}).get("Confidence") or 0)
        for group in document.get("LineItemGroups", []):
            for item in group.get("LineItems", []):
                line = {"description": "", "code": "", "qty": "", "unit_price": "", "total": ""}
                for field in item.get("LineItemExpenseFields", []):
                    key = LINE_KEYS.get(((field.get("Type") or {}).get("Text") or "").upper())
                    value = _text(field, "ValueDetection")
                    if key and value and not line[key]:
                        line[key] = value[:200]
                for key in ("qty", "unit_price", "total"):
                    amount = read_amount(line[key]) if line[key] else None
                    line[key] = str(amount) if amount is not None else ""
                if line["description"] or line["code"]:
                    out["lines"].append(_complete(line))
    return out


def _complete(line):
    """Fill what a line leaves out from the rest: qty 1, unit price = total ÷ qty."""
    qty = Decimal(line["qty"]) if line["qty"] else None
    price = Decimal(line["unit_price"]) if line["unit_price"] else None
    total = Decimal(line["total"]) if line["total"] else None
    if not qty:
        qty = (total / price).quantize(Decimal(1), rounding=ROUND_HALF_UP) if total and price else Decimal(1)
    if price is None and total is not None:
        price = (total / qty).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    line["qty"] = str(qty.quantize(Decimal(1), rounding=ROUND_HALF_UP)) if qty == qty.to_integral_value() else str(qty.normalize())
    line["unit_price"] = str(price) if price is not None else ""
    return line


# ---------------------------------------------------------------- reading

def read(store, upload, *, actor=None, source="web", pick=""):
    """Read one document: ``DocumentScan``. Charges one credit per page read (refunded on failure; blank pages
    and pages not chosen in ``pick`` are never read); the same file with the same pages already read in this
    company returns that scan without charging."""
    extension, data = _bytes(upload)
    pages, info = split_pages(extension, data, pick)
    whole = info["read"] + info["blank"] == list(range(1, info["of"] + 1))
    digest = hashlib.sha256(data if whole else data + f"|pages={info['read']}".encode()).hexdigest()
    earlier = DocumentScan.objects.filter(store=store, sha256=digest, status__in=("done", "billed")).first()
    if earlier is not None:
        return earlier
    name = upload.name[:160]
    entry = credits.charge(store, len(pages), actor=actor, reference=digest[:16], note=f"Baca {name}"[:200])
    scan = DocumentScan(store=store, name=name, sha256=digest, pages=len(pages), credits=len(pages),
        source=source, engine=ENGINE, created_by=actor)
    scan.file.save(name, ContentFile(data), save=False)
    try:
        scan.result = normalise(_textract_pages(pages))
        scan.result["pages"] = info
        for field in scan.result.get("fields", []):  # page numbers of the document, not of the pages sent
            if 1 <= field.get("page", 1) <= len(info["read"]):
                field["page"] = info["read"][field["page"] - 1]
    except ReaderError as error:
        credits.refund(entry, note=f"Gagal dibaca: {name}")
        scan.status, scan.error, scan.credits = "failed", str(error)[:300], 0
        scan.save()
        audit_log(store, actor, "document.read_failed", scan, error=scan.error)
        raise
    if not (scan.result.get("total") or scan.result.get("lines") or scan.result.get("supplier_name")):
        credits.refund(entry, note=f"Tidak ada isi tagihan: {name}")
        scan.status, scan.credits = "failed", 0
        scan.error = "Tidak ditemukan isi tagihan (supplier, baris, atau total) di dokumen ini."
        scan.save()
        raise ReaderError(scan.error)
    scan.save()
    audit_log(store, actor, "document.read", scan, pages=scan.pages, source=source)
    return scan


# ---------------------------------------------------------------- matching and making the bill

def match_supplier(store, result):
    suppliers = Supplier.objects.filter(store=store)
    npwp = result.get("supplier_npwp") or ""
    if npwp:
        for supplier in suppliers.exclude(npwp=""):
            if re.sub(r"\D", "", supplier.npwp) == npwp:
                return supplier
    name = (result.get("supplier_name") or "").strip()
    if not name:
        return None
    return suppliers.filter(name__iexact=name).first() or (
        suppliers.filter(name__icontains=name).first() if len(name) >= 5 else None)


def _typed(amount):
    """An amount as a person types it here: whole rupiah plain, cents after a comma (the bill reader's locale)."""
    if amount in (None, ""):
        return ""
    value = Decimal(str(amount))
    if value == value.to_integral_value():
        return str(value.quantize(Decimal(1), rounding=ROUND_HALF_UP))
    return str(value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)).replace(".", ",")


def _key(text):
    from apps.shops.customer_match import text_key
    return text_key(text)[:200]


def suggest(store, scan):
    """The review form's starting values: supplier, header and one row per line, each matched to a catalog
    SKU when its code, barcode or alias is known, or when this supplier's same line was matched before
    (``ScanLineMemory``), or by product name; else a cost line. Also the bill this supplier already has under
    the same number (``duplicate``) and the supplier's goods receipts not yet billed (``receipts``)."""
    from apps.catalog.models import Product

    from .bill_import import _goods
    result = scan.result or {}
    supplier = match_supplier(store, result)
    goods = _goods(store)
    names = {p.name.lower(): p for p in Product.objects.filter(store=store, is_active=True).only("name", "sku")}
    memory = {}
    if supplier is not None:
        memory = {m.text_key: m for m in ScanLineMemory.objects.filter(supplier=supplier).select_related(
            "product", "variant")}
    rows = []
    for line in result.get("lines", []):
        code = (line.get("code") or "").strip()
        description = (line.get("description") or "").strip()
        found, remembered = (goods.get(code.lower()) if code else None), False
        if found is None and memory:
            kept = memory.get(_key(description)) or (memory.get(_key(code)) if code else None)
            if kept is not None and kept.product.is_active and (kept.variant is None or kept.variant.is_active):
                found, remembered = (kept.product, kept.variant), True
        if found is None:
            product = names.get(description.lower())
            found = (product, None) if product else None
        sku = ""
        if found is not None:
            product, variant = found
            sku = variant.sku if variant else product.sku
        rows.append({"description": description or code, "sku": sku, "qty": line.get("qty") or "1",
            "price": _typed(line.get("unit_price")), "matched": bool(sku), "remembered": remembered})
    if not rows and result.get("total"):
        total = Decimal(result["total"]) - (Decimal(result["tax"]) if result.get("tax") else ZERO)
        rows.append({"description": result.get("supplier_name") or "Tagihan", "sku": "", "qty": "1",
            "price": _typed(total), "matched": False, "remembered": False})
    number = result.get("number", "")
    return {"supplier": supplier, "supplier_name": supplier.name if supplier else result.get("supplier_name", ""),
        "number": number, "date": result.get("date", ""), "due_date": result.get("due_date", ""),
        "tax": _typed(result.get("tax")), "total": result.get("total", ""), "rows": rows,
        "duplicate": duplicate_bill(store, supplier, number, scan=scan),
        "receipts": open_receipts(store, supplier, rows)}


def duplicate_bill(store, supplier, number, *, scan=None):
    """A live bill of this supplier under the same number (any case): the invoice was probably entered already."""
    from .models import Bill
    number = (number or "").strip()
    if supplier is None or not number:
        return None
    bills = Bill.objects.filter(store=store, supplier=supplier, number__iexact=number).exclude(
        status=Bill.STATUS_VOID)
    if scan is not None and scan.bill_id:
        bills = bills.exclude(pk=scan.bill_id)
    return bills.first()


def open_receipts(store, supplier, rows, limit=5):
    """The supplier's goods receipts not yet billed, best match first: per receipt line what was received
    and at what cost beside what the invoice says, and the invoice's goods lines the receipt does not hold."""
    from .models import GoodsReceipt
    if supplier is None:
        return []
    invoiced = {}
    for row in rows:
        sku = (row.get("sku") or "").strip().lower()
        if sku:
            qty, price = _plain(row.get("qty")), _plain(row.get("price"))
            seen = invoiced.setdefault(sku, {"qty": ZERO, "price": price})
            seen["qty"] += qty or ZERO
    out = []
    receipts = GoodsReceipt.objects.filter(store=store, supplier=supplier, bill__isnull=True).prefetch_related(
        "lines__product", "lines__variant").order_by("-received_on")[:20]
    for receipt in receipts:
        lines, skus = [], set()
        for line in receipt.lines.all():
            sku = (line.variant.sku if line.variant and line.variant.sku else line.product.sku) or ""
            skus.add(sku.lower())
            seen = invoiced.get(sku.lower())
            lines.append({"sku": sku, "description": line.description, "received": line.quantity,
                "cost": line.unit_cost, "invoiced": seen["qty"] if seen else None,
                "price": seen["price"] if seen else None,
                "qty_differs": bool(seen) and seen["qty"] != line.quantity,
                "price_differs": bool(seen) and seen["price"] is not None and seen["price"] != line.unit_cost})
        matched = sum(1 for line in lines if line["invoiced"] is not None)
        extra = [sku for sku in invoiced if sku not in skus]
        out.append({"receipt": receipt, "lines": lines, "matched": matched, "extra": extra,
            "exact": matched == len(lines) and not extra and not any(
                line["qty_differs"] or line["price_differs"] for line in lines)})
    out.sort(key=lambda item: (-item["matched"], -item["receipt"].received_on.toordinal()))
    return out[:limit]


def _plain(text):
    """A typed amount or quantity as a number (the bill reader's locale), ``None`` when unreadable."""
    from .opening_paste import parse_amount
    try:
        return parse_amount(str(text or "").strip()) if str(text or "").strip() else None
    except (ValueError, ArithmeticError):
        return None


def remember(scan, supplier, rows):
    """Keep each checked line's text → catalog item for this supplier, so its next invoice fills the SKU."""
    from django.db.models import F

    from .bill_import import _goods
    goods = None
    for row in rows:
        sku, key = (row.get("sku") or "").strip(), _key(row.get("description"))
        if not sku or not key or key == _key(sku):
            continue
        goods = goods if goods is not None else _goods(scan.store)
        found = goods.get(sku.lower())
        if found is None:
            continue
        product, variant = found
        memory, made = ScanLineMemory.objects.get_or_create(supplier=supplier, text_key=key,
            defaults={"store": scan.store, "product": product, "variant": variant})
        if not made:
            ScanLineMemory.objects.filter(pk=memory.pk).update(product=product, variant=variant, uses=F("uses") + 1)


def _cell(text):
    return str(text or "").replace(";", ",").replace("\t", " ").replace("\n", " ").strip()


def _form_date(text):
    day = read_date(text)
    return day.strftime("%d/%m/%Y") if day else _cell(text)


@transaction.atomic
def make_bill(scan, *, supplier_name, number, bill_date, due_date, tax, rows, actor=None, receive=True,
        warehouse=None, cost_category="6900"):
    """The checked review form → one bill through ``bill_import`` (goods by SKU, other rows as costs), the
    scanned file attached. ``rows`` = ``[{"sku" or "description", "qty", "price"}]``."""
    from . import bill_import
    _ready(scan)
    lines = [row for row in rows if (row.get("sku") or row.get("description") or "").strip()]
    if not lines:
        raise ReaderError("Isi paling sedikit satu baris barang atau biaya.")
    text = []
    for index, row in enumerate(lines):
        text.append(";".join([_cell(number), _cell(supplier_name), _form_date(bill_date) if bill_date else "",
            _form_date(due_date) if due_date else "", _cell(row.get("sku") or row.get("description")),
            _cell(row.get("qty") or "1"), _cell(row.get("price")), "", _cell(tax) if index == 0 else "", "Baca tagihan"]))
    plans = bill_import.plan(scan.store, "\n".join(text))
    try:
        bill = bill_import.create_all(scan.store, plans, actor=actor, receive=receive, warehouse=warehouse,
            cost_category=cost_category)[0]
    except bill_import.BillImportError as error:
        raise ReaderError(str(error)) from error
    return _finish(scan, bill, rows, actor)


def _finish(scan, bill, rows, actor):
    """What every bill made from a scan gets: the supplier's empty details filled from the document, the
    lines remembered, the file attached, the scan marked billed."""
    result = scan.result or {}
    supplier = bill.supplier
    changed = []
    for field, key in (("npwp", "supplier_npwp"), ("address", "supplier_address"), ("phone", "supplier_phone")):
        value = result.get(key, "")
        if value and not getattr(supplier, field):
            setattr(supplier, field, value[:Supplier._meta.get_field(field).max_length or 500])
            changed.append(field)
    if changed:
        supplier.save(update_fields=changed)
    remember(scan, supplier, rows)
    scan.file.open("rb")
    try:
        Attachment.objects.create(store=scan.store, kind="bill", object_id=str(bill.pk),
            file=ContentFile(scan.file.read(), name=scan.name), name=scan.name, size=scan.file.size,
            note="Dokumen yang dibaca otomatis", uploaded_by=actor)
    finally:
        scan.file.close()
    scan.bill, scan.status = bill, "billed"
    scan.save(update_fields=["bill", "status"])
    audit_log(scan.store, actor, "document.billed", bill, scan=scan.pk)
    return bill


def _ready(scan):
    if scan.bill_id and scan.bill.status != scan.bill.STATUS_VOID:
        raise ReaderError(f"Dokumen ini sudah menjadi tagihan {scan.bill.number or scan.bill.pk}.")
    if scan.status == "failed":
        raise ReaderError("Dokumen ini gagal dibaca; unggah ulang.")


@transaction.atomic
def make_bill_from_receipt(scan, receipt, *, number, bill_date, due_date, tax, rows, actor=None):
    """The checked invoice as the bill of a goods receipt (``receipts.bill_receipt``): the receipt's units are
    billed at the invoice's price per SKU (a difference goes to Selisih harga pembelian), so no stock moves
    again and GRNI is cleared."""
    from .receipts import ReceiptError, bill_receipt
    _ready(scan)
    if receipt.store_id != scan.store_id:
        raise ReaderError("Penerimaan barang tidak ditemukan.")
    if receipt.bill_id:
        raise ReaderError("Penerimaan ini sudah ditagih.")
    day = read_date(bill_date)
    if day is None:
        raise ReaderError("Isi tanggal tagihan.")
    due = read_date(due_date) if due_date else None
    if due_date and due is None:
        raise ReaderError("Jatuh tempo tidak terbaca.")
    taxed = _plain(tax) if str(tax or "").strip() else ZERO
    if taxed is None or taxed < 0:
        raise ReaderError("PPN tidak terbaca.")
    typed = {}
    for row in rows:
        sku = (row.get("sku") or "").strip().lower()
        price = _plain(row.get("price"))
        if sku and price is not None:
            typed.setdefault(sku, price)
    prices = {}
    for line in receipt.lines.select_related("product", "variant"):
        sku = (line.variant.sku if line.variant and line.variant.sku else line.product.sku) or ""
        if sku.lower() in typed:
            prices[line.pk] = typed[sku.lower()]
    try:
        bill = bill_receipt(receipt, number=(number or "").strip()[:40], bill_date=day, due_date=due, tax=taxed,
            prices=prices, notes="Baca tagihan", actor=actor)
    except ReceiptError as error:
        raise ReaderError(str(error)) from error
    return _finish(scan, bill, rows, actor)


def recent(store, limit=30):
    return list(DocumentScan.objects.filter(store=store).select_related("bill", "created_by")[:limit])
