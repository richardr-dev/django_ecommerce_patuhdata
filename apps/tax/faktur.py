"""Faktur Pajak Keluaran worksheet: the invoices and credit notes of a month as one row per line,
checked for what the tax office will reject, ready to copy into the DJP Coretax template.

This is NOT the Coretax XML. The official import is an Excel template converted to XML by DJP's
converter (versions change: the template and the converter have been on different versions), and the
field layout is not confirmed here, so the worksheet carries the data and the problems, and the
person fills the current template from it."""
import datetime
from decimal import ROUND_HALF_UP, Decimal

from apps.accounting.exports import Sheet
from apps.shops.currency import angka
from apps.tax.models import CreditNote, Invoice
from apps.tax.services import vat_amount

ZERO = Decimal(0)
LIMITATION = ("Lembar ini membantu mengisi template Faktur Pajak Keluaran dari DJP; ini bukan file XML "
    "Coretax. Unduh template dan converter terbaru dari pajak.go.id (bagian Coretax, Template XML dan "
    "Converter Excel ke XML), isi dari lembar ini, konversi, lalu impor di Coretax. Nomor Faktur Pajak "
    "resmi diterbitkan Coretax, bukan aplikasi ini.")


def _digits(value):
    return "".join(ch for ch in (value or "") if ch.isdigit())


def buyer_problem(npwp):
    """None when the buyer id looks usable: NPWP 15/16 digits or an NIK of 16 digits."""
    digits = _digits(npwp)
    if not digits:
        return "NPWP/NIK pembeli kosong"
    if len(digits) not in (15, 16):
        return "NPWP/NIK pembeli bukan 15 atau 16 digit"
    return None


def _spread(total, parts):
    """Split ``total`` over ``parts`` weights to whole rupiah, the last takes the remainder."""
    weight = sum(parts, ZERO)
    out, used = [], ZERO
    for index, part in enumerate(parts):
        if index == len(parts) - 1:
            out.append(total - used)
        else:
            share = (total * part / weight).quantize(Decimal(1), ROUND_HALF_UP) if weight else ZERO
            out.append(share)
            used += share
    return out


def month_range(year, month):
    first = datetime.date(year, month, 1)
    return first, (first.replace(day=28) + datetime.timedelta(days=4)).replace(day=1) - datetime.timedelta(days=1)


def is_pos_digunggung(invoice):
    """A walk-in register sale with no buyer NPWP/NIK: reported to DJP as one digunggung total for
    the month, never as its own faktur line (``CLAUDE.md``, Kasir (POS) §9)."""
    return bool(invoice.order_id) and invoice.order.channel == "pos" and not _digits(invoice.buyer_npwp)


def rows(store, year, month):
    """``{"invoices": [...], "notes": [...], "problems": [...], "digunggung": {...}}``; each row of
    ``invoices``/``notes`` is a dict per line. POS walk-in sales are summed into ``digunggung``
    instead of being listed (or flagged as a missing-NPWP problem)."""
    first, last = month_range(year, month)
    all_invoices = list(Invoice.objects.filter(store=store, issued_on__gte=first, issued_on__lte=last, tax__gt=0
        ).exclude(status__in=[Invoice.STATUS_VOID, Invoice.STATUS_DRAFT]).exclude(order__order_type="opening"
        ).select_related("order").prefetch_related("items").order_by("issued_on", "number"))
    digunggung_invoices = [invoice for invoice in all_invoices if is_pos_digunggung(invoice)]
    invoices = [invoice for invoice in all_invoices if invoice not in digunggung_invoices]
    notes = CreditNote.objects.filter(store=store, issued_on__gte=first, issued_on__lte=last, tax__gt=0,
        status=CreditNote.STATUS_ISSUED).select_related("invoice").prefetch_related("items").order_by(
        "issued_on", "number")
    out = {"invoices": [], "notes": [], "problems": [], "digunggung": {"count": len(digunggung_invoices),
        "dpp": sum((invoice.tax_base for invoice in digunggung_invoices), ZERO),
        "tax": sum((invoice.tax for invoice in digunggung_invoices), ZERO)}}
    for invoice in invoices:
        items = list(invoice.items.all())
        issue = buyer_problem(invoice.buyer_npwp)
        if issue:
            out["problems"].append((invoice.number, issue))
        if not items:
            out["problems"].append((invoice.number, "Invoice tanpa baris barang/jasa"))
            continue
        dpp = _spread(invoice.tax_base, [item.line_total for item in items])
        ppn = _spread(invoice.tax, [item.line_total for item in items])
        for number, (item, d, v) in enumerate(zip(items, dpp, ppn, strict=True), 1):
            out["invoices"].append({"number": invoice.number, "date": invoice.issued_on, "line": number,
                "buyer": invoice.buyer_name, "npwp": _digits(invoice.buyer_npwp), "address": invoice.buyer_address,
                "code": item.sku, "name": item.description, "unit": item.unit, "qty": item.quantity,
                "price": item.unit_price, "discount": item.discount, "dpp": d, "rate": invoice.tax_rate, "ppn": v,
                "issue": issue or ""})
    for note in notes:
        items = list(note.items.all())
        dpp = _spread(note.subtotal, [item.line_total for item in items]) if items else []
        ppn = _spread(note.tax, [item.line_total for item in items]) if items else []
        if not items:
            out["problems"].append((note.number, "Nota retur tanpa baris"))
        for number, (item, d, v) in enumerate(zip(items, dpp, ppn, strict=True), 1):
            out["notes"].append({"number": note.number, "date": note.issued_on, "line": number,
                "invoice": note.invoice.number, "buyer": note.buyer_name, "npwp": _digits(note.buyer_npwp),
                "code": item.sku, "name": item.description, "qty": item.quantity, "price": item.unit_price,
                "dpp": d, "ppn": v})
    return out


def workbook(store, year, month):
    from openpyxl import Workbook
    data = rows(store, year, month)
    wb = Workbook()
    notes_sheet = Sheet(wb, "Catatan", store, f"Faktur Pajak Keluaran {month:02d}/{year}", first=True)
    for sentence in LIMITATION.split(". "):
        notes_sheet.line(sentence.strip().rstrip(".") + ".")
    notes_sheet.blank()
    notes_sheet.header("Dokumen", "Masalah yang perlu diperbaiki sebelum impor")
    for number, issue in data["problems"]:
        notes_sheet.add(number, issue)
    if not data["problems"]:
        notes_sheet.add("—", "Tidak ada masalah ditemukan.")
    if data["digunggung"]["count"]:
        notes_sheet.blank()
        notes_sheet.line(f"{data['digunggung']['count']} struk kasir tanpa NPWP/NIK pembeli (DPP "
            f"Rp{angka(data['digunggung']['dpp'])}, PPN Rp{angka(data['digunggung']['tax'])}) dilaporkan sebagai "
            "satu angka digunggung, bukan per struk.")
    notes_sheet.finish()

    sheet = Sheet(wb, "Faktur keluaran", store, f"{month:02d}/{year}")
    sheet.header("No. invoice", "Tanggal", "Baris", "Pembeli", "NPWP/NIK pembeli", "Alamat pembeli", "Kode",
        "Nama barang/jasa", "Satuan", "Qty", "Harga satuan", "Diskon", "DPP", "Tarif PPN %", "PPN", "Periksa")
    for r in data["invoices"]:
        sheet.add(r["number"], r["date"], r["line"], r["buyer"], r["npwp"], r["address"], r["code"], r["name"],
            r["unit"], r["qty"], r["price"], r["discount"], r["dpp"], r["rate"], r["ppn"], r["issue"])
    sheet.finish("A5")

    retur = Sheet(wb, "Nota retur", store, f"{month:02d}/{year}")
    retur.header("No. nota", "Tanggal", "Baris", "Atas invoice", "Pembeli", "NPWP/NIK pembeli", "Kode",
        "Nama barang/jasa", "Qty", "Harga satuan", "DPP", "PPN")
    for r in data["notes"]:
        retur.add(r["number"], r["date"], r["line"], r["invoice"], r["buyer"], r["npwp"], r["code"], r["name"],
            r["qty"], r["price"], r["dpp"], r["ppn"])
    retur.finish("A5")
    return wb, data


# ── Coretax XML (ImporFK.xml) ────────────────────────────────────────────────
# Structure from the published "Sample Faktur PK Template v1.4" / converter v1.6 as described by a
# third-party guide (Sipajak, updated 12 Nov 2026). The DJP sample and its XSD (TaxInvoice.xsd) were NOT
# read from pajak.go.id, and an import into Coretax has NOT been tested: a person must upload the file
# once on the Coretax import screen (or compare it with DJP's sample) before relying on it.
XML_NOTE = ("File XML ini mengikuti sample resmi DJP (Sample Faktur PK Template v1.4, template Excel v1.6.1, "
    "dicek 3 Desember 2026) tetapi BELUM diuji impor di Coretax. Coba impor satu bulan kecil dulu. Nomor Faktur "
    "Pajak resmi tetap diterbitkan Coretax.")
UNIT_CODE = __import__("re").compile(r"^UM\.\d{4}$")
TRX_DPP_LAIN, TRX_NORMAL = "04", "01"


def _tin16(value):
    """NPWP as Coretax wants it: 16 digits (a 15-digit NPWP gets a leading 0); None when it cannot be one."""
    digits = _digits(value)
    if len(digits) == 15:
        digits = "0" + digits
    return digits if len(digits) == 16 else None


def _rupiah(value):
    return f"{Decimal(value).quantize(Decimal('0.01'), ROUND_HALF_UP):f}".rstrip("0").rstrip(".") or "0"


def xml_document(store, year, month):
    """``(xml bytes or None, skipped [(number, reason)], warnings [text], digunggung_count)``. Only
    invoices that pass every check are written; the rest are listed so nothing disappears silently.
    POS walk-in sales (no buyer NPWP) are left out on purpose, not counted as a problem: they are
    reported to DJP as one digunggung total instead (``tax/spt.py``)."""
    from xml.etree import ElementTree as ET

    from apps.tax.services import tax_profile

    seller = _tin16(tax_profile(store).npwp)
    first, last = month_range(year, month)
    all_invoices = Invoice.objects.filter(store=store, issued_on__gte=first, issued_on__lte=last, tax__gt=0
        ).exclude(status__in=[Invoice.STATUS_VOID, Invoice.STATUS_DRAFT]).exclude(order__order_type="opening"
        ).select_related("order__customer").prefetch_related("items").order_by("issued_on", "number")
    digunggung = sum(1 for invoice in all_invoices if is_pos_digunggung(invoice))
    invoices = [invoice for invoice in all_invoices if not is_pos_digunggung(invoice)]
    skipped, warnings, written = [], [], 0
    if seller is None:
        return None, [("—", "NPWP penjual (profil pajak) harus 16 digit")], warnings, digunggung
    root = ET.Element("TaxInvoiceBulk", {"xmlns:xsi": "http://www.w3.org/2001/XMLSchema-instance",
        "xsi:noNamespaceSchemaLocation": "TaxInvoice.xsd"})
    ET.SubElement(root, "TIN").text = seller
    listing = ET.SubElement(root, "ListOfTaxInvoice")
    for invoice in invoices:
        items = list(invoice.items.all())
        buyer = _tin16(invoice.buyer_npwp)
        reasons = []
        if buyer is None:
            reasons.append("NPWP/NIK pembeli harus 15 atau 16 digit")
        if not items:
            reasons.append("tanpa baris barang/jasa")
        for item in items:
            if not UNIT_CODE.match((item.unit or "").strip()):
                reasons.append(f"satuan “{item.unit or 'kosong'}” harus kode UM Coretax (UM.0001–UM.0039)")
                break
        rate = invoice.tax_rate
        if rate not in (Decimal(11), Decimal(12)):
            reasons.append(f"tarif PPN {rate}% belum didukung pembuat XML (hanya 11% dan 12%)")
        if reasons:
            skipped.append((invoice.number, "; ".join(reasons)))
            continue
        other_base_mode = rate == Decimal(11)  # 11% is charged as 12% on 11/12 of the price (TrxCode 04)
        node = ET.SubElement(listing, "TaxInvoice")
        for tag, text in (("TaxInvoiceDate", invoice.issued_on.isoformat()), ("TaxInvoiceOpt", "Normal"),
                ("TrxCode", TRX_DPP_LAIN if other_base_mode else TRX_NORMAL), ("AddInfo", ""), ("CustomDoc", ""),
                ("CustomDocMonthYear", ""), ("RefDesc", invoice.number), ("FacilityStamp", ""),
                ("SellerIDTKU", seller + "000000"), ("BuyerTin", buyer), ("BuyerDocument", "TIN"),
                ("BuyerCountry", "IDN"), ("BuyerDocumentNumber", "-"), ("BuyerName", invoice.buyer_name),
                ("BuyerAdress", invoice.buyer_address if invoice.buyer_address not in ("", "-") else invoice.buyer_name),
                ("BuyerEmail", invoice.order.customer.email if invoice.order.customer_id else ""),
                ("BuyerIDTKU", buyer + "000000")):
            ET.SubElement(node, tag).text = text
        goods = ET.SubElement(node, "ListOfGoodService")
        dpp = _spread(invoice.tax_base, [item.line_total for item in items])
        booked_vat = ZERO
        for item, line_dpp in zip(items, dpp, strict=True):
            other = (line_dpp * Decimal(11) / Decimal(12)).quantize(Decimal(1), ROUND_HALF_UP) if other_base_mode else line_dpp
            vat = vat_amount(other, Decimal(12) if other_base_mode else rate)   # rounded down, as the invoice
            booked_vat += vat
            line = ET.SubElement(goods, "GoodService")
            for tag, text in (("Opt", "A" if item.product_id else "B"), ("Code", "000000"), ("Name", item.description),
                    ("Unit", item.unit.strip()), ("Price", _rupiah(item.unit_price)), ("Qty", _rupiah(item.quantity)),
                    ("TotalDiscount", _rupiah(item.discount)), ("TaxBase", _rupiah(line_dpp)),
                    ("OtherTaxBase", _rupiah(other)), ("VATRate", "12" if other_base_mode else _rupiah(rate)),
                    ("VAT", _rupiah(vat)), ("STLGRate", "0"), ("STLG", "0")):
                ET.SubElement(line, tag).text = text
        if abs(booked_vat - invoice.tax) > 1:
            warnings.append(f"{invoice.number}: PPN di XML Rp{booked_vat:,.0f} berbeda dari invoice Rp{invoice.tax:,.0f} "
                "karena pembulatan per baris; samakan sebelum lapor.".replace(",", "."))
        written += 1
    if not written:
        return None, skipped, warnings, digunggung
    ET.indent(root)
    return (b'<?xml version="1.0" encoding="utf-8" ?>\n' + ET.tostring(root, encoding="utf-8"),
        skipped, warnings, digunggung)



# ── Retur Faktur Pajak Masukan: the month's purchase returns in DJP's Excel template (converter v1.6) ──
#
# DJP's "Sample Retur Faktur PM Template v.1.1.xlsx" (in ConverterEfakturCoretax v1.6 from pajak.go.id, read on
# 2026-12-03): sheet Retur (row 1 "NPWP Pembeli", row 2 group labels, row 3 headers, data, END) and sheet DetailRetur
# (headers, data, END). The person checks it, converts it with DJP's converter and imports the XML at e-Faktur ›
# Retur Pajak Masukan. Each return line must repeat the supplier's faktur (name, unit, price, DPP Nilai Lain), which
# these books do not all know (no Coretax unit on a bill line), so what needs checking is listed on sheet Periksa.

RETUR_GROUPS = ["trancationdocdata"] * 7 + ["footer"] * 4   # as DJP spells it
RETUR_HEAD = ["Baris", "Nomor Faktur", "NPWP Penjual", "Tanggal Retur", "DPP Retur", "DPP Lain Retur", "PPN Retur",
              "PPnBM Retur", "Total DPP Retur", "Total DPP Lain Retur", "Total PPN Retur", "Total PPnBM Retur"]
DETAIL_HEAD = ["Baris", "Jenis Barang Jasa", "Nama Barang Jasa", "Kode Barang Jasa", "Jumlah Barang Jasa",
               "Satuan Ukur Barang Jasa", "Harga Satuan", "Jumlah Barang Retur", "Diskon Retur", "DPP Retur",
               "Flag DPP Lain Retur", "DPP Lain Retur", "PPN Retur", "Tarif PPnBM", "PPNBM Retur"]
DEFAULT_UNIT = "UM.0018"          # Unit; the supplier's faktur may use another unit code
OTHER_BASE_FROM = datetime.date(2025, 1, 1)   # from 2025 ordinary goods carry PPN 12% on DPP Nilai Lain 11/12


def _money2(value):
    return Decimal(value).quantize(Decimal("0.01"), ROUND_HALF_UP)


def retur_masukan(store, year, month):
    """``(returns, problems)``: per debit note of the month on a bill with PPN, its header and lines in DJP's terms.
    ``problems`` is ``[(note number, what to check)]``."""
    from apps.accounting.models import DebitNote
    first, last = month_range(year, month)
    notes = DebitNote.objects.filter(store=store, note_date__gte=first, note_date__lte=last, tax__gt=0).exclude(
        status="void").select_related("bill", "supplier").prefetch_related("items__bill_item").order_by(
        "note_date", "number")
    out, problems = [], []
    for note in notes:
        bill = note.bill
        other = bill.bill_date >= OTHER_BASE_FROM
        number, seller = _digits(bill.number), _digits(note.supplier.npwp)
        if len(number) != 17:
            problems.append((note.number, (f"nomor faktur pajak penjual “{bill.number}” harus 17 digit (isi di kolom "
                "Nomor Faktur)")))
        if len(seller) not in (15, 16):
            problems.append((note.number, f"NPWP {note.supplier.name} harus 16 digit"))
        lines = []
        for item in note.items.all():
            dpp = _money2(item.line_total)
            other_base = _money2(dpp * 11 / 12) if other else dpp
            vat = _money2(other_base * (Decimal(12) if other else Decimal(11)) / 100)
            source = item.bill_item
            lines.append({"kind": "A" if source.product_id else "B", "name": source.description, "code": "000000",
                "quantity": source.quantity, "unit": DEFAULT_UNIT, "price": _money2(source.unit_price),
                "returned": item.quantity, "discount": ZERO, "dpp": dpp, "flag": "Yes" if other else "No",
                "other_base": other_base, "vat": vat})
        dpp, other_base, vat = (sum((line[key] for line in lines), ZERO) for key in ("dpp", "other_base", "vat"))
        if abs(vat - note.tax) > 1:
            problems.append((note.number, (f"PPN retur dihitung {angka(vat)}, nota debit mencatat {angka(note.tax)}; "
                "samakan dengan faktur penjual")))
        problems.append((note.number, (f"satuan diisi {DEFAULT_UNIT} (Unit) dan flag DPP Nilai Lain "
            f"“{'Yes' if other else 'No'}”: samakan dengan faktur penjual")))
        out.append({"note": note, "number": number or bill.number, "seller": seller, "date": note.note_date,
            "dpp": dpp, "other_base": other_base, "vat": vat, "lines": lines})
    return out, problems


def retur_masukan_workbook(store, year, month):
    """DJP's retur template filled with the month's purchase returns, plus a Periksa sheet. ``(workbook, count)``."""
    from openpyxl import Workbook

    from apps.tax.services import tax_profile
    returns, problems = retur_masukan(store, year, month)
    book = Workbook()
    head = book.active
    head.title = "Retur"
    head.append(["NPWP Pembeli", _digits(tax_profile(store).npwp)])
    head.append(RETUR_GROUPS)
    head.append(RETUR_HEAD)
    detail = book.create_sheet("DetailRetur")
    detail.append(DETAIL_HEAD)
    for row, item in enumerate(returns, start=1):
        on = datetime.datetime(item["date"].year, item["date"].month, item["date"].day)
        head.append([str(row), item["number"], item["seller"], on, item["dpp"], item["other_base"], item["vat"], 0,
            item["dpp"], item["other_base"], item["vat"], 0])
        head.cell(head.max_row, 4).number_format = "DD/MM/YYYY"
        for line in item["lines"]:
            detail.append([row, line["kind"], line["name"], line["code"], line["quantity"], line["unit"],
                line["price"], line["returned"], line["discount"], line["dpp"], line["flag"], line["other_base"],
                line["vat"], 0, 0])
    head.append(["END"])
    detail.append(["END"])
    check = book.create_sheet("Periksa")
    check.append(["Nota debit", "Yang perlu dicek sebelum konversi"])
    for number, text in problems:
        check.append([number, text])
    check.append([])
    check.append(["", ("Buka file ini, periksa, lalu konversi dengan Converter e-Faktur Coretax dari pajak.go.id "
        "(pilih Retur Faktur Masukan). Impor XML-nya di Coretax: e-Faktur › Retur Pajak Masukan. Lembar Periksa ini "
        "boleh dihapus sebelum konversi.")])
    for sheet, widths in ((head, [8, 22, 20, 14, 14, 14, 14, 12, 16, 18, 16, 16]),
                          (detail, [8, 10, 30, 10, 12, 14, 14, 12, 10, 14, 12, 14, 14, 10, 10]), (check, [18, 110])):
        for index, width in enumerate(widths, start=1):
            sheet.column_dimensions[sheet.cell(1, index).column_letter].width = width
    return book, len(returns)
