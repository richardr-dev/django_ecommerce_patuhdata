"""Orders typed into our own template (``parsers/order_template``): the workbook, the check, and the import.

The import is the ordinary one (``services.import_orders``), so a typed order is the same as one from Seller Center: it
takes stock, makes its invoice, waits in Piutang marketplace and is settled by the income report. The difference is the
buyer: a marketplace file masks them, a person types them, so they become a customer (``services._typed_customer``)."""
import datetime
import io

from django.conf import settings
from django.utils import timezone

from apps.shops.audit import log as audit_log

from . import import_check, import_files, order_jobs
from .adapters import PLATFORMS
from .models import SalesChannel
from .parsers import order_template as reader
from .services import get_or_create_channel, import_orders, match_listings, shops_on

STATES = set(reader.STATUSES.values())
FILE = "template-pesanan-marketplace.xlsx"
WIDTHS = [12, 14, 18, 22, 20, 8, 13, 13, 13, 24, 16, 36, 18, 18, 14, 18, 11]
NOTES = {
    "tanggal": "Hari pembeli memesan, hari/bulan/tahun, mis. 12/10/2026.",
    "marketplace": "Pilih dari daftar.",
    "toko": "Nama toko Anda di marketplace itu. Boleh kosong bila hanya punya satu.",
    "no_pesanan": "Nomor pesanan persis seperti di Seller Center. Laporan penghasilan dicocokkan lewat nomor ini.",
    "sku": "Pilih dari daftar (sheet Daftar SKU). Satu baris per barang; barang lain di pesanan yang sama memakai nomor yang sama.",
    "jumlah": "Bilangan bulat 1 ke atas.",
    "harga_satuan": "Harga per unit yang dibayar pembeli, sebelum diskon pesanan.",
    "diskon_pesanan": "Potongan dari Anda (penjual) untuk pesanan itu. Tulis sekali per pesanan.",
    "ongkir_pembeli": "Ongkir yang dibayar pembeli lewat pesanan ini. Tulis sekali per pesanan.",
    "nama_pelanggan": "Nama pembeli. Tersimpan di Pelanggan.",
    "no_hp": "Nomor HP pembeli. Nomor yang sudah ada di Pelanggan dipakai lagi, tidak dobel.",
    "alamat": "Alamat kirim.", "kota": "Kota atau kabupaten.", "provinsi": "Provinsi.", "kurir": "Mis. J&T Express.",
    "no_resi": "Nomor resi.",
    "status": "Selesai, Dikirim, Diproses, Batal atau Retur. Kosong = Selesai. Batal dan Retur tidak menjadi penjualan.",
}


def workbook(store, platform=""):
    """The template as ``.xlsx`` bytes, with the company's own SKUs and shops to pick from. ``platform`` (a
    reader platform code) only makes its Contoh rows that marketplace's: the file still takes every marketplace."""
    from openpyxl import Workbook
    from openpyxl.comments import Comment
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.worksheet.datavalidation import DataValidation

    from apps.tax.sales_template import ROWS, catalog_rows
    catalog = catalog_rows(store)
    shops = list(SalesChannel.objects.filter(store=store, is_active=True, platform__in=("shopee", "tokopedia",
        "tiktok_shop", "lazada")).order_by("pk").values_list("name", flat=True))
    dark, ice = PatternFill("solid", fgColor="0B6FB8"), PatternFill("solid", fgColor="BFE8FB")
    book = Workbook()

    def head(sheet, titles, widths, required=()):
        for cell, title, width in zip(sheet[1], titles, widths, strict=True):
            cell.font = Font(bold=True, color="FFFFFF" if title in required else "012441")
            cell.fill = dark if title in required else ice
            cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
            sheet.column_dimensions[cell.column_letter].width = width
        sheet.freeze_panes = "A2"

    data = book.active
    data.title = reader.SHEET
    data.append(reader.COLUMNS)
    head(data, reader.COLUMNS, WIDTHS, reader.REQUIRED)
    letter = {name: data.cell(1, i + 1).column_letter for i, name in enumerate(reader.COLUMNS)}
    for cell, name in zip(data[1], reader.COLUMNS, strict=True):
        cell.comment = Comment(("Wajib. " if name in reader.REQUIRED else "Boleh kosong. ") + NOTES[name],
            settings.PLATFORM_NAME, width=300, height=110)
    for row in range(2, ROWS + 2):
        # Text keeps a typed 12/10/2026, an 18-digit order number and the first 0 of a phone as they were typed.
        for name in ("tanggal", "no_pesanan", "sku", "no_hp", "no_resi"):
            data[f"{letter[name]}{row}"].number_format = "@"
        for name in ("harga_satuan", "diskon_pesanan", "ongkir_pembeli"):
            data[f"{letter[name]}{row}"].number_format = "#,##0"

    sample = book.create_sheet("Contoh")
    sample.append(reader.COLUMNS + ["penjelasan"])
    skus = ([row[0] for row in catalog] or ["SKU-001", "SKU-002"])[:2]
    day = (timezone.localdate() - datetime.timedelta(days=3)).strftime("%d/%m/%Y")
    for row in (
            [day, "Shopee", "", "2610CONTOH1", skus[0], 2, 75000, 5000, 12000, "Budi Santoso", "081234567890", "Jl. Merdeka 1",
             "Bandung", "Jawa Barat", "J&T Express", "JT1234567890", "Selesai", "Satu pesanan dengan dua barang: nomor pesanan sama."],
            [day, "Shopee", "", "2610CONTOH1", skus[-1], 1, 50000, "", "", "", "", "", "", "", "", "", "",
             "Barang kedua. Pembeli, diskon dan ongkir cukup ditulis sekali."],
            [day, "TikTok Shop", "", "5790CONTOH2", skus[0], 1, 75000, "", "", "Ibu Sari", "", "", "Surabaya", "Jawa Timur", "", "",
             "Batal", "Pesanan batal: dicatat, tetapi bukan penjualan."]):
        if platform:
            row[1] = next((label for label, code in reader.MARKETPLACES.items() if code == platform), row[1])
        sample.append(row)
    head(sample, reader.COLUMNS + ["penjelasan"], WIDTHS + [60])

    lists = book.create_sheet("Daftar SKU")
    lists.append(["SKU", "Nama barang", "Harga jual", "Stok sekarang"])
    for sku, name, price, stock in catalog:
        lists.append([sku, name, float(price or 0), stock])
    head(lists, ["SKU", "Nama barang", "Harga jual", "Stok sekarang"], [24, 44, 14, 14])

    choices = book.create_sheet("Pilihan")
    choices.append(["marketplace", "status", "toko"])
    columns = (list(reader.MARKETPLACES), list(reader.STATUSES), shops)
    for i in range(max(len(values) for values in columns)):
        choices.append([values[i] if i < len(values) else None for values in columns])
    head(choices, ["marketplace", "status", "toko"], [18, 14, 28])

    guide = book.create_sheet("Petunjuk")
    guide.append(["Kolom", "Isi"])
    for name in reader.COLUMNS:
        guide.append([name + (" (wajib)" if name in reader.REQUIRED else ""), NOTES[name]])
    guide.append(["Cara pakai", ("Isi sheet Pesanan mulai baris 2, lalu unggah di Marketplace › Impor & rekonsiliasi. "
        "Sheet lain tidak dibaca. Pesanan yang sama tidak masuk dua kali.")])
    head(guide, ["Kolom", "Isi"], [26, 100])

    def rule(name, **options):
        check = DataValidation(errorTitle=name, error=NOTES[name], showErrorMessage=True, **options)
        data.add_data_validation(check)
        check.add(f"{letter[name]}2:{letter[name]}{ROWS + 1}")
    rule("marketplace", type="list", formula1=f"=Pilihan!$A$2:$A${len(reader.MARKETPLACES) + 1}")
    rule("status", type="list", formula1=f"=Pilihan!$B$2:$B${len(reader.STATUSES) + 1}")
    rule("jumlah", type="whole", operator="greaterThanOrEqual", formula1="1")
    if shops:       # a warning: a shop not added yet may be named, and is then refused by name or made
        rule("toko", type="list", formula1=f"=Pilihan!$C$2:$C${len(shops) + 1}", errorStyle="warning")
    if catalog:     # a warning: a bundle or a marketplace's own code is not in the list and still matches
        rule("sku", type="list", formula1=f"='Daftar SKU'!$A$2:$A${len(catalog) + 1}", errorStyle="warning")
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


def _groups(store, upload):
    """``[{"platform", "label", "name", "channel" or None, "orders"}]``, one per shop. Refuses a shop it cannot tell."""
    groups, problems = {}, []
    for platform, shop, order in reader.parse(upload, today=timezone.localdate()):
        key = (platform, shop.casefold())
        if key not in groups:
            label, mine = PLATFORMS[platform].label, shops_on(store, platform)
            found = next((c for c in mine if c.name.casefold() == shop.casefold()), None) if shop else \
                mine[0] if len(mine) == 1 else None
            if found is None and SalesChannel.objects.filter(store=store, name__iexact=shop or f"Toko {label}", is_active=False).exists():
                problems.append(f"Baris {order.rows[0]}: toko “{shop or label}” sedang nonaktif. Aktifkan dulu di Toko marketplace")
            elif found is None and mine:
                names = ", ".join(c.name for c in mine)
                problems.append(f"Baris {order.rows[0]}: " + (f"toko “{shop}” tidak ada di {label}" if shop
                    else f"isi kolom toko, Anda punya {len(mine)} toko di {label}") + f" (pilih {names})")
            groups[key] = {"platform": platform, "label": label, "channel": found,
                "name": found.name if found else shop or f"Toko {label}", "orders": []}
        groups[key]["orders"].append(order)
    if problems:
        raise reader.TemplateProblems(problems)
    merged = {}     # a shop named on some rows and left empty on others is one shop
    for group in groups.values():
        key = group["channel"].pk if group["channel"] else (group["platform"], group["name"].casefold())
        merged.setdefault(key, {**group, "orders": []})["orders"].extend(group["orders"])
    for group in merged.values():
        seen = {}
        for order in group["orders"]:
            if order.external_id in seen:
                problems.append(f"Baris {order.rows[0]}: isi kolom toko pesanan {order.external_id} sama di semua barisnya")
            seen[order.external_id] = order
    if problems:
        raise reader.TemplateProblems(problems)
    return list(merged.values())


def plan(store, upload):
    """What the file will do, per shop, without writing anything."""
    groups = _groups(store, upload)
    orders = [order for group in groups for order in group["orders"]]
    for group in groups:
        group["report"] = import_check.check(store, group["platform"], group["orders"], states=STATES, channel=group["channel"])
    days = [timezone.localdate(order.placed_at) for order in orders]
    return {"groups": groups, "orders": len(orders), "first": min(days), "last": max(days),
        "buyers": sum(1 for order in orders if order.buyer_name or order.phone),
        "from_sheet": sum(group["report"]["from_sheet"] for group in groups),
        "todo": sum(group["report"]["counts"][key] for group in groups for key in ("new", "update", "cancelled"))}


def apply(store, upload, *, actor=None):
    """Import every shop's orders. ``{"results": [(shop, summary)], "jobs": [job]}``: a large file goes to the worker."""
    groups = _groups(store, upload)
    large = sum(len(group["orders"]) for group in groups) > order_jobs.DIRECT_LIMIT
    results, jobs = [], []
    for group in groups:
        channel = group["channel"]
        if channel is None and shops_on(store, group["platform"]):      # a second new shop named in the same file
            channel = SalesChannel.objects.create(store=store, platform=group["platform"], name=group["name"][:120],
                connection="csv")
            match_listings(channel)
        channel = channel or get_or_create_channel(store, group["platform"], name=group["name"][:120])
        kept = import_files.keep_orders(channel, upload, group["orders"], actor=actor)
        if large:
            jobs.append(order_jobs.queue(channel, group["orders"], file_name=upload.name, actor=actor,
                options={"states": sorted(STATES), "finished_only": True, "include_cancelled": True}))
            continue
        summary = import_orders(channel, group["orders"], file_name=upload.name, imported_by=actor, finished_only=True,
            states=STATES)
        audit_log(store, actor, "channel.orders_imported", channel, source="template", file=upload.name,
            created=summary["created"], updated=summary["updated"], duplicates=summary["duplicates"],
            cancelled=summary["cancelled"], errors=len(summary["errors"]), imported_file=kept.pk)
        results.append((channel, summary))
    return {"results": results, "jobs": jobs,
        "days": [timezone.localdate(order.placed_at) for group in groups for order in group["orders"]]}
