"""Label & struk: the company's own print designs (product label, shipping label, cashier receipt).

A design is a ``PrintLayout`` row whose ``options`` pass through ``clean`` here, so the print pages never meet a
missing or impossible value. A company without designs prints with ``default_options``, which look like the prints
did before designs existed. Sizes are millimetres, text is in points. The page that prints is also the preview and
what a thermal printer gets directly (``static/js/printer.js`` draws that same page), so all three always agree."""
from django.db import IntegrityError, transaction

from apps.shops.models import PrintLayout

KINDS = dict(PrintLayout.KINDS)
MAX_LAYOUTS = 30                       # per kind
DOTS_PER_MM = 8                        # 203 dpi, the common thermal head
PT_MM = 0.3528

ELEMENTS = {"name": "Nama barang", "detail": "Warna / ukuran", "price": "Harga", "code": "Kode (angka barcode)",
    "sku": "SKU", "barcode": "Barcode", "qr": "Kode QR", "store": "Nama toko", "text": "Teks sendiri"}
# key: (name, label width, height, labels side by side, gap between them, sheet)
PRESETS = {
    "50x30": ("Thermal 50 × 30 mm", 50, 30, 1, 0, "roll"),
    "40x30": ("Thermal 40 × 30 mm", 40, 30, 1, 0, "roll"),
    "33x15": ("Thermal 33 × 15 mm, 3 berjajar", 33, 15, 3, 2, "roll"),
    "30x20": ("Thermal 30 × 20 mm, 3 berjajar", 30, 20, 3, 2, "roll"),
    "58x40": ("Thermal 58 × 40 mm", 58, 40, 1, 0, "roll"),
    "100x50": ("Thermal 100 × 50 mm", 100, 50, 1, 0, "roll"),
    "a4": ("Kertas A4, 3 × 8 label", 70, 37, 3, 0, "a4"),
}
PAPERS = {"100x150": "Thermal 100×150 mm", "100x100": "Thermal 100×100 mm", "a6": "A6", "a4": "A4 (4 label per halaman)"}
SHIPPING_SHOWS = {"logo": "Logo toko", "weight": "Berat paket", "shipping_cost": "Ongkir", "total": "Total pesanan",
    "sender": "Pengirim", "sender_phone": "No. HP pengirim", "items": "Daftar barang", "sku": "Kolom SKU",
    "notes": "Catatan pembeli", "order_code": "Barcode nomor pesanan"}
RECEIPT_SHOWS = {"logo": "Logo toko", "address": "Alamat outlet", "phone": "Telepon outlet", "npwp": "NPWP (bila PKP)",
    "cashier": "Nama kasir", "customer": "Nama pelanggan", "sku": "SKU barang", "tax": "Rincian DPP dan PPN",
    "invoice": "Nomor invoice", "qr": "QR struk online"}
SIZES = {"kecil": "Kecil", "normal": "Normal", "besar": "Besar"}
RECEIPT_WIDTHS = {"80": "80 mm", "58": "58 mm"}


class LayoutError(Exception):
    """A design that cannot be printed or saved, in words for the person editing it."""


def _number(value, low, high, name, *, step=1):
    try:
        number = float(str(value).replace(",", "."))
    except ValueError as exc:
        raise LayoutError(f"{name} harus berupa angka.") from exc
    if not low <= number <= high:             # also refuses NaN
        raise LayoutError(f"{name} harus antara {low} dan {high}.")
    number = round(number / step) * step
    return int(number) if step == 1 else round(number, 2)


def _text(value, limit):
    return "\n".join(line.rstrip() for line in str(value or "").replace("\r", "").split("\n")).strip()[:limit]


def _shows(value, known, default):
    given = value if isinstance(value, dict) else {}
    return {key: bool(given.get(key, key in default)) for key in known}


def _choice(value, known, default):
    return str(value) if str(value) in known else default


# Product label: free placement

def auto_elements(w, h):
    """A tidy label for any size: name, size, barcode as wide as the label, code and price in the last row."""
    m = 1.5 if w >= 40 else 1.0
    inner_w, inner_h, low = w - 2 * m, h - 2 * m, h < 18
    foot = max(2.6, inner_h * (.24 if low else .18))
    name = inner_h * (.24 if low else .25)
    detail = 0 if low else inner_h * .13
    bars = inner_h - foot - name - detail - (0.8 if low else 1.6)

    def pt(height, lines=1):
        return max(4, min(40, round(height / (lines * 1.2 * PT_MM) * 2) / 2))

    def item(kind, x, y, width, height, size, **more):
        return {"type": kind, "x": round(x, 2), "y": round(y, 2), "w": round(width, 2), "h": round(height, 2),
            "size": size, "bold": False, "align": "left", "text": "", **more}
    out = [item("name", m, m, inner_w, name, pt(name, 1 if low else 2), bold=True)]
    if detail:
        out.append(item("detail", m, m + name, inner_w, detail, min(pt(detail), 11)))
    top = m + name + detail + (.4 if low else .8)
    out.append(item("barcode", m, top, inner_w, bars, 8, align="center"))
    out.append(item("code", m, h - m - foot, inner_w * .56, foot, min(pt(foot) * .75 // .5 * .5, 10)))
    out.append(item("price", m + inner_w * .56, h - m - foot, inner_w * .44, foot, min(pt(foot), 14), bold=True, align="right"))
    return out


def preset(key):
    _name, w, h, cols, gap, sheet = PRESETS[key]
    return {"w": w, "h": h, "cols": cols, "gap": gap, "sheet": sheet, "elements": auto_elements(w, h)}


def _clean_label(data):
    w = _number(data.get("w", 50), 15, 210, "Lebar label", step=.5)
    h = _number(data.get("h", 30), 8, 297, "Tinggi label", step=.5)
    cols = _number(data.get("cols", 1), 1, 8, "Label berjajar")
    gap = _number(data.get("gap", 0), 0, 20, "Jarak antar label", step=.5)
    sheet = _choice(data.get("sheet"), ("roll", "a4"), "roll")
    if cols * w + (cols - 1) * gap > 210:
        raise LayoutError("Label berjajar lebih lebar dari 210 mm. Kurangi lebar label atau jumlah berjajar.")
    raw = data.get("elements")
    raw = auto_elements(w, h) if raw is None else raw
    if not isinstance(raw, list) or len(raw) > 20:
        raise LayoutError("Paling banyak 20 bagian dalam satu label.")
    elements = []
    for row in raw:
        if not isinstance(row, dict) or row.get("type") not in ELEMENTS:
            raise LayoutError("Ada bagian label yang tidak dikenal.")
        name = ELEMENTS[row["type"]]
        width = min(_number(row.get("w", 10), 1, 210, f"Lebar {name}", step=.01), w)
        height = min(_number(row.get("h", 5), 1, 297, f"Tinggi {name}", step=.01), h)
        # A part dragged past the edge comes back inside: the printer would cut it off.
        x = max(0, min(_number(row.get("x", 0), -300, 300, "Posisi", step=.01), w - width))
        y = max(0, min(_number(row.get("y", 0), -300, 300, "Posisi", step=.01), h - height))
        elements.append({"type": row["type"], "x": round(x, 2), "y": round(y, 2), "w": width, "h": height,
            "size": _number(row.get("size", 8), 4, 60, f"Ukuran huruf {name}", step=.5), "bold": bool(row.get("bold")),
            "align": _choice(row.get("align"), ("left", "center", "right"), "left"),
            "text": _text(row.get("text"), 120) if row["type"] == "text" else ""})
    if not elements:
        raise LayoutError("Label masih kosong. Tambahkan paling sedikit satu bagian.")
    return {"w": w, "h": h, "cols": cols, "gap": gap, "sheet": sheet, "elements": elements}


def _clean_shipping(data):
    return {"paper": _choice(data.get("paper"), PAPERS, "100x150"),
        "show": _shows(data.get("show"), SHIPPING_SHOWS, SHIPPING_SHOWS),
        "to_size": _choice(data.get("to_size"), SIZES, "normal"), "mask_phone": bool(data.get("mask_phone")),
        "footer": _text(data.get("footer"), 200)}


def _clean_receipt(data):
    return {"width": _choice(data.get("width"), RECEIPT_WIDTHS, "80"), "size": _choice(data.get("size"), SIZES, "normal"),
        "show": _shows(data.get("show"), RECEIPT_SHOWS, set(RECEIPT_SHOWS) - {"sku", "qr"}),
        "header": _text(data.get("header"), 300), "footer": _text(data.get("footer"), 300),
        "copies": _number(data.get("copies", 1), 1, 3, "Jumlah salinan"), "auto_print": bool(data.get("auto_print")),
        "drawer": bool(data.get("drawer")), "cut": bool(data.get("cut", True))}


_CLEAN = {"label": _clean_label, "shipping": _clean_shipping, "receipt": _clean_receipt}


def clean(kind, data):
    return _CLEAN[kind](data if isinstance(data, dict) else {})


def default_options(kind):
    return preset("50x30") if kind == "label" else clean(kind, {})


def for_print(store, kind, pk=None):
    """The design to print with: the asked one, else the company's default, else the built-in one (unsaved)."""
    rows = PrintLayout.objects.filter(store=store, kind=kind)
    found = rows.filter(pk=pk).first() if str(pk or "").isdigit() else None
    found = found or rows.filter(is_default=True).first()
    if found is None:
        return PrintLayout(store=store, kind=kind, name="Bawaan", options=default_options(kind))
    try:
        found.options = clean(kind, found.options)
    except LayoutError:                       # a row from an older version must still print something
        found.options = default_options(kind)
    return found


@transaction.atomic
def save(store, kind, *, name, options, layout=None, default=False, actor=None):
    from apps.shops.audit import log as audit_log
    if kind not in KINDS:
        raise LayoutError("Jenis cetakan tidak dikenal.")
    name = " ".join(str(name or "").split())[:60]
    if not name:
        raise LayoutError("Isi nama desain, misalnya Label rak 50 × 30.")
    options = clean(kind, options)
    rows = PrintLayout.objects.select_for_update().filter(store=store, kind=kind)
    others = rows.exclude(pk=layout.pk) if layout else rows
    if others.filter(name__iexact=name).exists():
        raise LayoutError(f"Nama {name} sudah dipakai desain lain.")
    if layout is None and len(rows) >= MAX_LAYOUTS:
        raise LayoutError(f"Paling banyak {MAX_LAYOUTS} desain. Hapus yang tidak dipakai.")
    created = layout is None
    layout = layout or PrintLayout(store=store, kind=kind)
    # The first design of a kind is the one to use; a default stays default until another one takes over.
    layout.is_default = bool(default) or layout.is_default or not others.filter(is_default=True).exists()
    if layout.is_default:
        others.filter(is_default=True).update(is_default=False)
    layout.name, layout.options = name, options
    try:
        with transaction.atomic():
            layout.save()
    except IntegrityError as exc:             # two people saving the same name at the same moment
        raise LayoutError(f"Nama {name} sudah dipakai desain lain.") from exc
    audit_log(store, actor, "print_layout.created" if created else "print_layout.updated", layout, nama=name,
        jenis=KINDS[kind])
    return layout


@transaction.atomic
def remove(layout, *, actor=None):
    """Delete a design; the next one of its kind becomes the default. An outlet using it falls back to the default."""
    from apps.shops.audit import log as audit_log
    store, kind, was_default = layout.store, layout.kind, layout.is_default
    audit_log(store, actor, "print_layout.deleted", layout, nama=layout.name, jenis=KINDS[kind])
    layout.delete()
    following = PrintLayout.objects.filter(store=store, kind=kind).first() if was_default else None
    if following:
        following.is_default = True
        following.save(update_fields=["is_default", "updated_at"])


def barcode_too_dense(code, width_mm):
    """True when a bar of this code would be narrower than two dots of a 203 dpi head, which scanners often miss."""
    from apps.orders.barcodes import module_count
    modules = module_count(code)
    return not modules or width_mm * DOTS_PER_MM / modules < 2


def masked_phone(phone):
    """0812****5678: enough for a courier to recognise, not enough to copy from a parcel."""
    text = str(phone or "")
    return text if len(text) < 8 else f"{text[:4]}{'*' * (len(text) - 8) or '*'}{text[-4:]}"


# What the label page draws

def label_parts(options, label, store_name, *, show_price=True):
    """``[{"kind", "style", "text" | "svg"}]`` of one product label. The style is built here because a template would
    print a decimal comma, which CSS throws away."""
    from apps.orders.barcodes import code128_svg, qr_svg
    from apps.shops.currency import current
    values = {"name": label.name, "detail": label.detail, "price": current().format(label.price), "code": label.code,
        "sku": label.sku, "store": store_name}
    parts = []
    for row in options["elements"]:
        kind = row["type"]
        if kind == "price" and not show_price:
            continue
        part = {"kind": kind, "size": f"{row['size']:g}", "style": f"left:{row['x']}mm;top:{row['y']}mm;width:{row['w']}mm;height:{row['h']}mm;"
            f"font-size:{row['size']}pt;font-weight:{700 if row['bold'] else 400};text-align:{row['align']}"}
        if kind in ("barcode", "qr"):
            part["svg"] = code128_svg(label.code) if kind == "barcode" else qr_svg(label.code)
        else:
            part["text"] = row["text"] if kind == "text" else values[kind]
        parts.append(part)
    return parts


def sheet_size(options):
    """``(page width, page height, rows per page)`` in mm: a roll feeds one row of labels per page."""
    if options["sheet"] == "a4":
        return 210, 297, max(int(297 // options["h"]), 1)
    return options["cols"] * options["w"] + (options["cols"] - 1) * options["gap"], options["h"], 1


def dense_barcodes(options, labels):
    """The codes too long for this design's barcode, so the page can say so before a roll is wasted."""
    widths = [row["w"] for row in options["elements"] if row["type"] == "barcode"]
    return [label.code for label in labels if widths and barcode_too_dense(label.code, min(widths))]
