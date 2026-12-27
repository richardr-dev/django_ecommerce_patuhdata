"""Turn an uploaded sheet (our template, a sales sheet kept in Excel, or Accurate's own import files) into
the rows the two bulk pages already understand: ``invoice_rows`` for Buat banyak invoice (tab separated, the
paste format) and ``receipt_rows`` for Impor penerimaan. Nothing is written here; the pages check the rows and
show what is wrong before anything is saved."""
import datetime
import re
from decimal import ROUND_HALF_UP, Decimal

from django.utils import timezone

from apps.shops.models import Customer
from apps.shops.tabular import read_rows, read_sheets


def _clean(value):
    return re.sub(r"[\t\r\n]+", " ", value or "").strip()


def _first(row, *names):
    return next((row[n] for n in names if row.get(n)), "")


def _phone(text):
    """An Indonesian mobile number Excel stored as a number lost its leading 0 (081298765432 → 81298765432): give it
    back, so the customer gets the number as typed and is found again by it. Anything else stays as written."""
    digits = (text or "").strip()
    digits = digits.removesuffix(".0")
    return "0" + digits if digits.isdigit() and digits.startswith("8") and 9 <= len(digits) <= 12 else text


# Headers naming the order number, compared with only letters and digits ("No. Pesanan" = "nopesanan"). Rows
# sharing it are one invoice; without such a column every row is an invoice of its own.
ORDER_HEADERS = {"nopesanan", "nomorpesanan", "idpesanan", "kodepesanan", "nopesananshopee", "orderid", "orderno",
    "ordernumber", "ordersn", "noorder", "nomororder", "ref", "noref", "referensi", "notransaksi", "nomortransaksi",
    "idtransaksi", "noinvoicemarketplace"}


def _squash(text):
    return re.sub(r"[^a-z0-9]", "", (text or "").lower())


def _order_header(headers):
    return next((h for h in headers if _squash(h) in ORDER_HEADERS), None)


def _amount(text):
    """Digits of a sheet amount as a plain number text (the cells were already cleaned by the reader)."""
    text = (text or "").strip()
    return re.sub(r"[^\d,.-]", "", text)


def _number(text):
    """A sheet amount as a float: "1,198,000", "1.198.000" or 1198000.0. None when unreadable."""
    text = _amount(text)
    if not text:
        return None
    if re.fullmatch(r"-?\d{1,3}([.,]\d{3})+", text):          # thousands separators only
        text = re.sub(r"[.,]", "", text)
    else:
        text = text.replace(",", ".") if text.count(",") == 1 and "." not in text else text.replace(",", "")
    try:
        return float(text)
    except ValueError:
        return None


def _paste_number(value):
    """A number as the paste reads it: whole rupiah plain, cents after a comma (a dot is a thousands mark). Rounded
    half up (Python's ``round`` on a float rounds 0,125 to 0,12 and works on binary fractions)."""
    value = Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return str(int(value)) if value == value.to_integral_value() else f"{value:.2f}".replace(".", ",")


def whole_price(total, qty):
    """``(unit price, discount)`` in whole rupiah for a line whose total is given: the price rounded up and the few
    rupiah over taken off as the line's discount, so qty x price - discount is exactly the total (100.000 for 3 pcs =
    3 x 33.334 - 2). Dividing instead gave 33.333,33 a unit and a line of 99.999,99, short of the file."""
    from decimal import ROUND_CEILING
    total = Decimal(str(total)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    qty = Decimal(str(qty))
    price = (total / qty).quantize(Decimal(1), rounding=ROUND_CEILING)
    return price, price * qty - total


# Indonesian headers of the sales sheet → the English ones the reader works with (both are accepted).
SALES_ALIASES = {
    "date": ("tanggal", "tgl", "tanggal penjualan"),
    "sku": ("kode barang", "kode produk", "sku produk"),
    "qty": ("jumlah", "kuantitas", "jumlah barang"),
    "customer name": ("nama pelanggan", "nama pembeli", "pembeli"),
    "address": ("alamat", "alamat kirim", "alamat pengiriman", "adress"),
    "phone number": ("no. hp", "no hp", "nomor hp", "no. whatsapp", "whatsapp", "telepon", "no. telepon"),
    "district": ("kecamatan", "kota", "kabupaten/kota", "kota/kabupaten", "kecamatan/kota"),
    "province": ("provinsi",),
    "sales channel": ("saluran penjualan", "saluran", "channel", "sales chanel", "sales chanel (pilih salah satu)",
                      "sales channel (pilih salah satu)", "saluran penjualan (pilih salah satu)"),
    "sales": ("penjualan", "total penjualan", "harga jual total"),
    "net sales": ("penjualan bersih", "diterima", "net"),
    "unit price": ("harga satuan",),
    "due date": ("jatuh tempo",),
}


def _sales_headers(headers, rows):
    """Rename Indonesian headers to the English names; a header already in English is left as it is. A header
    written with "_" for a space (the template's ``nama_pelanggan``) reads like "nama pelanggan"."""
    spaced = [h.replace("_", " ").strip() for h in headers]
    if spaced != list(headers):
        rows = [{key.replace("_", " ").strip(): value for key, value in row.items()} for row in rows]
        headers = spaced
    rename = {}
    for english, names in SALES_ALIASES.items():
        if english in headers:
            continue
        found = next((name for name in names if name in headers), None)
        if found:
            rename[found] = english
    if not rename:
        return headers, rows
    return ([rename.get(h, h) for h in headers],
            [{rename.get(key, key): value for key, value in row.items()} for row in rows])


SHIPPING_WORDS = re.compile(r"ongkir|ongkos|kirim|pengiriman|ekspedisi|shipping|freight|delivery|transport|"
    r"angkut", re.IGNORECASE)


def _customer_names(store):
    return {c.customer_code.lower(): c.name for c in Customer.objects.filter(store=store, customer_code__gt="")}


SPLIT_COLUMNS = ("sales", "net sales", "discount", "diskon")          # an order's amount: shared over its items
ONCE_COLUMNS = ("ongkir", "ongkos kirim", "ongkir dibayar", "ongkir ditagih")   # one per order: first row only


def _split_merged(store, rows, merges, notes):
    """A sales sheet that merges an order's cells over its item rows. Text (date, buyer, status...) was already
    given to every row by the reader. An amount merged over the rows is the order's figure, not each item's:
    Penjualan / Penjualan Bersih / Diskon are shared over the items in proportion to their catalog price x qty
    (by quantity when a SKU has no price), the last item taking the rupiah left over, so the invoice totals what
    the cell says; an ongkir stays on the first row only."""
    from .invoice_batch import _products

    products, shared = None, 0
    for column in SPLIT_COLUMNS:
        for block in merges.get(column, []):
            total = _number(rows[block[0]].get(column, ""))
            if total is None:
                continue
            if products is None:
                products = _products(store)
            weights = []
            for index in block:
                qty = _number(rows[index].get("qty", "")) or 1
                item = products.get((rows[index].get("sku") or "").strip().lower())
                price = getattr(item, "effective_price", None) or getattr(item, "price", None)
                weights.append(Decimal(str(qty)) * (Decimal(str(price)) if price else 1))
            whole, left = sum(weights) or 1, Decimal(str(total))
            for n, index in enumerate(block):
                part = left if n == len(block) - 1 else (Decimal(str(total)) * weights[n] / whole).quantize(Decimal(1), rounding=ROUND_HALF_UP)
                left -= part
                rows[index][column] = _paste_number(float(part))
            shared += 1
    for column in ONCE_COLUMNS:
        for block in merges.get(column, []):
            for index in block[1:]:
                rows[index][column] = ""
    if shared:
        notes.append(f"{shared} angka di sel gabungan (merge) dibaca sebagai nilai satu pesanan dan dibagi ke "
                     "barangnya menurut harga katalog, jadi total invoice sama dengan angka di sel itu. "
                     "Periksa harga per barang di pratinjau.")


ORDER_KEY = "no. pesanan"
# Sheets of the downloaded template that only help filling it in.
TEMPLATE_SHEETS = {"petunjuk", "daftar sku", "pilihan", "contoh"}
SALES_COLUMNS = {"tanggal": "date", "sku": "sku", "jumlah": "qty", "nama_pelanggan": "customer name",
                 "saluran_penjualan": "sales channel"}


def _sales_sheets(store, upload, notes):
    """Every sales sheet of the file as one list of rows (English keys, the order number under ``ORDER_KEY``),
    checked against the template: a workbook kept one sheet per month is read whole. A sheet with neither SKU nor
    Jumlah titles (a recap, the template's Petunjuk) is left out; one with some of the required titles but not all
    is skipped with a note (refused only when no sheet can be read). A line naming no item, date or buyer (a hint
    under the titles, a total row) is not a sale. Rows with no No. Pesanan are grouped per date + customer + channel into one invoice numbered ``AUTO-yymmdd-xxxxxx``
    (the same rows give the same number, so uploading them again finds the invoice already made)."""
    from .sales_template import HEAD, check, is_sales_row
    sheets, short, helpers = [], [], set()
    fixes = {key: [] for key, _text in FIX_NOTES}
    for title, headers, rows, merges, numbers in read_sheets(upload):
        if title.strip().lower() in TEMPLATE_SHEETS:
            helpers.add(title.strip().lower())
            continue
        renamed, rows = _sales_headers(headers, rows)
        merges = {dict(zip(headers, renamed)).get(h, h): blocks for h, blocks in merges.items()}
        if not {"sku", "qty"} & set(renamed):
            continue
        missing = [name for name, key in SALES_COLUMNS.items() if key not in renamed]
        if missing:
            short.append((title, missing))
            continue
        _split_merged(store, rows, merges, notes)
        order = _order_header(renamed)
        for row in rows:
            row[ORDER_KEY] = (row.get(order) or "").strip() if order else ""
        kept = [(row, number) for row, number in zip(rows, numbers) if is_sales_row(row)]
        _fill_gaps(title, kept, fixes)
        sheets.append((title, kept))
    if not sheets and not short and "contoh" in helpers:
        raise ValueError("Sheet Penjualan masih kosong. Sheet Contoh hanya contoh dan tidak pernah diimpor: tulis "
                         "penjualan Anda di sheet Penjualan, lalu unggah lagi.")
    if not sheets:
        missing = short[0][1] if short else list(SALES_COLUMNS)
        where = f" di sheet {short[0][0]}" if short and short[0][0] and len(short) == 1 else ""
        raise ValueError(f"File belum sesuai template: kolom {', '.join(missing)} tidak ada{where}. Unduh template "
                         f"penjualan di halaman ini (kolom: {', '.join(HEAD)}) dan isi sesuai petunjuknya.")
    for title, missing in short:                         # a helper sheet beside the sales: said, not refused
        notes.append(f"Sheet {title} dilewati: kolom {', '.join(missing)} tidak ada. Bila sheet itu berisi "
                     "penjualan, lengkapi judul kolomnya lalu unggah lagi.")
    named = len([1 for _title, kept in sheets if kept]) > 1
    _say_fixes(fixes, named, notes)
    rows = [row for _title, kept in sheets for row, _n in kept]
    labels = [f"Sheet {title} baris {n}" if named else f"Baris {n}" for title, kept in sheets for _row, n in kept]
    if not rows:
        raise ValueError("Tidak ada baris penjualan yang bisa dibaca di file ini.")
    check(rows, labels)
    from .sales_template import _date
    worded = []
    for label, row in zip(labels, rows):
        day = _date(row.get("date", ""))
        if day:
            row["date"] = f"{day:%d/%m/%Y}"
        for key in ("ongkir", "ongkos kirim"):
            text = (row.get(key) or "").strip()
            if text and _number(text) is None:            # "COD", "Ke Gudang AB Shop": a remark, not an amount
                worded.append(f"{label} “{text}”")
                row[key] = ""
    if worded:
        notes.append(f"{len(worded)} baris berisi tulisan di kolom Ongkir, dianggap tanpa ongkir: "
                     + "; ".join(worded[:10]) + (f"; dan {len(worded) - 10} lagi" if len(worded) > 10 else "")
                     + ". Tulis keterangan di kolom lain; Ongkir hanya angka.")
    if len(sheets) > 1:
        notes.append(f"{len(rows)} baris dari {len(sheets)} sheet dibaca: "
                     + ", ".join(title for title, kept in sheets if kept) + ".")
    _number_orders(rows, notes)
    return rows


MONTH_WORDS = {"jan": 1, "januari": 1, "january": 1, "feb": 2, "februari": 2, "february": 2, "mar": 3, "maret": 3,
    "march": 3, "apr": 4, "april": 4, "mei": 5, "may": 5, "jun": 6, "juni": 6, "june": 6, "jul": 7, "juli": 7,
    "july": 7, "agu": 8, "agt": 8, "agustus": 8, "aug": 8, "august": 8, "sep": 9, "sept": 9, "september": 9,
    "okt": 10, "oktober": 10, "oct": 10, "october": 10, "nov": 11, "november": 11, "des": 12, "desember": 12,
    "dec": 12, "december": 12}
CARRIED = ("date", "customer name", "phone number", "address", "district", "province", "sales channel", "status")


def sheet_months(title):
    """The months a sheet is named after: "November" → {11}, "Juni-Juli" → {6, 7}, "Penjualan" → set()."""
    return {MONTH_WORDS[word] for word in re.findall(r"[a-z]+", (title or "").lower()) if word in MONTH_WORDS}


NOT_SOLD = "Tanpa pembeli"   # the status given to a row with neither buyer nor channel: listed, skipped by default
NO_CHANNEL = "Tanpa saluran"  # a buyer but no channel: listed, skipped unless the person chooses Penjualan
SENT_AWAY = re.compile(r"\b(ke|kirim\s*ke)\s*(gudang|gdg)\b|\bkirim\s*ke\b", re.IGNORECASE)   # goods sent to a warehouse or mitra
ORDER_DATE = re.compile(r"(\d{2})(\d{2})(\d{2})[0-9A-Z]{6,}")   # Shopee's order number starts yymmdd


def _fill_gaps(title, kept, fixes):
    """What a person's own sales book leaves out, filled the way they meant it, never guessed beyond that (2026-12-10,
    read against the owner's "Stock Keluar"). Returns the rows to keep; every change is counted for the notes.

    * **the next item of an order**: a row with an item but no buyer and no channel, dated like the row above (or not
      dated), is that order continued; it takes its date, buyer, address, channel, status and No. Pesanan.
    * **not a sale**: an item with neither buyer nor channel on a day of its own (goods sent to another warehouse, a
      sample) gets the status "Tanpa pembeli", which "Status di file" skips unless the person chooses otherwise.
    * **a buyer the marketplace hid**: a channel but no name → "Pembeli <channel>"; a name but no channel → "Langsung".
    * **dates**: in a sheet named after a month, a date Excel turned around (02/11 read month-first as 11 February) is
      turned back, and a year Excel's fill handle counted up (14/11/2027, 2028…) is set back to the row above's; an
      empty or time-only date ("00:00:00") takes the date of the row above.
    * **Jumlah** empty on an item row is 1 (one pair); a row with no item at all (and no ongkir) is left out."""
    from .sales_template import _date
    months, today = sheet_months(title), timezone.localdate()
    above, out = None, []
    for row, number in kept:
        where = (title, number)
        text = {key: " ".join((row.get(key) or "").split()) for key in ("sku", "date", "customer name", "sales channel")}
        if not text["sku"]:
            # Nothing to sell and nothing to count (no Jumlah, no amount): a remark line, left out. A row with a
            # quantity or an amount but no SKU stays, and the check names it.
            if not any(_number(row.get(key) or "") for key in ("ongkir", "ongkos kirim", "qty", "sales", "net sales")):
                fixes["no_item"].append(where)
                continue
            out.append((row, number))
            continue
        day = _date(text["date"]) if text["date"] else None
        if months and day:
            if day.month not in months and day.day in months:     # Excel read 02/11 as 11 February
                try:
                    day = day.replace(month=day.day, day=day.month)
                    fixes["dates"].append(where)
                except ValueError:
                    pass
            before = _date(above.get("date", "")) if above else None
            if day.month in months and (day.year > today.year or day > today and before and day.year > before.year):
                day = day.replace(year=before.year if before else today.year)      # the fill handle counted the year up
                fixes["years"].append(where)
            if day.month not in months:                            # still outside the sheet: the order number says
                found = ORDER_DATE.match((row.get(ORDER_KEY) or "").upper())
                try:
                    from_order = found and datetime.date(2000 + int(found[1]), int(found[2]), int(found[3]))
                except ValueError:
                    from_order = None
                if from_order and from_order.month in months:
                    day = from_order
                    fixes["order_dates"].append(where)
            row["date"] = f"{day:%d/%m/%Y}"
        if not text["customer name"] and not text["sales channel"] and above is not None and (
                day is None or _date(above.get("date", "")) == day):
            for key in CARRIED:
                row[key] = above.get(key, "")
            if not row.get(ORDER_KEY):
                row[ORDER_KEY] = above.get(ORDER_KEY, "")
            fixes["items"].append(where)
        else:
            # Only an empty cell or one that lost its date ("00:00:00") takes the row above's; a date typed wrong
            # (31/02/2026) is named by the check, never replaced.
            lost = not text["date"] or re.fullmatch(r"\d{1,2}:\d{2}(:\d{2})?", text["date"])
            if day is None and lost and above is not None and above.get("date"):
                row["date"] = above["date"]
                fixes["undated"].append(where)
            remark = " ".join(str(value or "") for key, value in row.items()
                              if any(word in key for word in ("ongkir", "ongkos", "description", "keterangan", "catatan")))
            if (not text["customer name"] and not text["sales channel"]) or (
                    not text["customer name"] and SENT_AWAY.search(remark)):
                row["customer name"], row["sales channel"], row["status"] = NOT_SOLD, "Langsung", NOT_SOLD
                fixes["not_sold"].append(where)
            elif not text["customer name"]:
                row["customer name"] = f"Pembeli {text['sales channel']}"
                fixes["buyers"].append(where)
            elif not text["sales channel"]:
                row["sales channel"], row["status"] = "Langsung", NO_CHANNEL
                fixes["channels"].append(where)
        if not (row.get("qty") or "").strip():
            row["qty"] = "1"
            fixes["qty"].append(where)
        out.append((row, number))
        above = row   # a row set aside passes that on to the items under it
    kept[:] = out


FIX_NOTES = (
    ("items", ("baris hanya berisi SKU dan Jumlah: dianggap barang kedua dari pesanan di atasnya (tanggal, pembeli, "
               "saluran dan status ikut baris di atas)")),
    ("not_sold", ("baris tanpa pembeli (dan tanpa saluran, atau bertulisan “ke gudang” / “kirim ke”: barang dikirim ke "
                  "gudang lain atau mitra, sampel) diberi status “Tanpa "
                  "pembeli” dan dilewati; catat di Pindah gudang atau Penyesuaian stok, atau pilih lain di Status di "
                  "file")),
    ("dates", "tanggal tertukar hari dan bulannya oleh Excel, dibetulkan sesuai bulan di nama sheet"),
    ("years", "tahun ikut bertambah saat tanggal ditarik di Excel (mis. 14/11/2027), dikembalikan ke tahun baris di atasnya"),
    ("order_dates", "tanggal di luar bulan sheet diganti tanggal dari No. Pesanan (Shopee: yymmdd di depan)"),
    ("undated", "baris tanpa tanggal yang terbaca memakai tanggal baris di atasnya"),
    ("buyers", "baris tanpa Nama Pelanggan (nama disembunyikan marketplace) dicatat atas nama “Pembeli <saluran>”"),
    ("channels", ("baris tanpa Saluran Penjualan diberi status “Tanpa saluran” dan dilewati; isi salurannya, atau "
                  "pilih Penjualan di Status di file untuk mencatatnya sebagai penjualan langsung")),
    ("qty", "baris tanpa Jumlah dihitung 1"),
    ("no_item", "baris tanpa SKU dan tanpa ongkir dilewati"),
)


def _say_fixes(fixes, named, notes):
    def where(found):
        shown = [f"sheet {t} baris {n}" if named else f"baris {n}" for t, n in found[:8]]
        return ", ".join(shown) + (f", dan {len(found) - 8} lagi" if len(found) > 8 else "")
    for key, text in FIX_NOTES:
        if fixes[key]:
            notes.append(f"{len(fixes[key])} {text}: {where(fixes[key])}.")


def _number_orders(rows, notes):
    import hashlib

    from .sales_template import _date
    loose, made = 0, {}
    for row in rows:
        if row[ORDER_KEY]:
            continue
        loose += 1
        day = _date(row.get("date", ""))
        key = "|".join([day.isoformat() if day else row.get("date", ""), " ".join(row.get("customer name", "").lower().split()),
                        " ".join(row.get("sales channel", "").lower().split())])
        if key not in made:
            digest = hashlib.sha1(key.encode()).hexdigest()[:6].upper()
            made[key] = f"AUTO-{day:%y%m%d}-{digest}" if day else f"AUTO-{digest}"
        row[ORDER_KEY] = made[key]
    if loose:
        notes.append(f"{loose} baris tanpa No. Pesanan digabung per tanggal, pelanggan dan saluran menjadi "
                     f"{len(made)} invoice bernomor AUTO-…. Isi No. Pesanan bila satu pelanggan berbelanja dua kali "
                     "di hari dan saluran yang sama.")


def invoice_rows(store, upload):
    """``(text, notes)``: paste rows for Buat banyak invoice.

    Three layouts, told apart by their headers:
    - **Accurate** ``sales-invoice-import-file``: CUSTOMER NO, NUMBER, DATE, ITEM:ITEM NO, ITEM:QUANTITY... A row
      without customer number continues the invoice above it. Customer numbers must already be in Pelanggan.
      A row with no item but an EXPENSE:EXPENSE VALUE (Accurate's "biaya lain") becomes the invoice's ongkir
      (4200, outside PPN); a negative one is left out and counted.
    - **Sales sheet** (our template: Date, SKU, Qty, Customer Name, Address, Phone Number, District, Province,
      Sales Channel, Status, Sales, Net Sales, Ongkir, optional No. Pesanan / Ref): one invoice per row, or per Ref. ``Sales`` is
      the line total at the retail price, so the price is Sales / Qty; ``Net Sales`` (what the company keeps
      after the mitra or marketplace cut) makes the rest a line discount, so the invoice shows both. ``Ongkir``
      is the courier cost the company paid (an expense, not billed). A Sales Channel naming a mitra puts the
      sale under that mitra. The Status text is kept in the paste's status column; what each status becomes
      (sale, return = invoiced and credited back, or left out) is decided by ``invoice_batch.parse_paste``."""
    merges = {}
    numbers = []
    try:
        headers, rows = read_rows(upload, merges=merges, numbers=numbers)
    except ValueError:
        if not upload.name.lower().endswith(".xlsx"):
            raise
        headers, rows = [], []           # the first sheet is empty: the sales may be on another (read below)
    notes, out = [], []
    if "item:item no" in headers:
        names, unknown, skipped, shipping_rows, charge_rows = _customer_names(store), [], 0, 0, 0
        code = number = date = due = ""
        for index, row in enumerate(rows, 2):
            if row.get("customer no"):
                code, number = row["customer no"], row.get("number") or f"XLS-{index}"
                date, due = row.get("date", ""), row.get("due date", "")
            name = names.get(code.lower())
            if not name:
                if code not in unknown:
                    unknown.append(code)
                continue
            if row.get("item:item no"):
                qty, price = row.get("item:quantity", ""), row.get("item:unitprice", "")
                discount = row.get("item:item discount (rp)", "")
                percent = row.get("item:item discount (%)", "")
                if not discount and percent and price:
                    amounts = (_number(qty or "1"), _number(price), _number(percent))
                    if None in amounts:
                        discount = ""
                    else:   # whole rupiah, half up (``round`` on floats rounds 0,5 to even and drifts)
                        count, unit, pct = (Decimal(str(x)) for x in amounts)
                        discount = str((count * unit * pct / 100).quantize(Decimal(1), rounding=ROUND_HALF_UP))
                out.append([number, name, date, due, row["item:item no"], qty, _amount(price), _amount(discount),
                            "", "", "", "", "", ""])
            # An expense ("biaya lain") may share the row with an item or stand alone. Shipping by its name is the
            # invoice's ongkir; any other is a line on the invoice under that name, so the total matches Accurate.
            fee = _number(row.get("expense:expense value", ""))
            if fee and fee > 0:
                label = (row.get("expense:expense name") or row.get("expense:expense note") or "Biaya lain").strip()
                if SHIPPING_WORDS.search(label):
                    shipping_rows += 1
                    out.append([number, name, date, due, "", "", "", "", "", "", "", _paste_number(fee), "", ""])
                else:
                    charge_rows += 1
                    out.append([number, name, date, due, label[:120], "1", _paste_number(fee), "", "", "", "",
                                "", "", ""])
            elif not row.get("item:item no"):
                skipped += 1
        if unknown:
            shown = ", ".join(unknown[:10]) + (" …" if len(unknown) > 10 else "")
            raise ValueError(f"Nomor pelanggan {shown} belum ada di Pelanggan. Impor pelanggan dulu "
                             "(Pelanggan › Impor pelanggan), lalu unggah file ini lagi.")
        if skipped:
            notes.append(f"{skipped} baris tanpa kode barang dan tanpa biaya dilewati.")
        if shipping_rows:
            notes.append(f"{shipping_rows} biaya lain bernama ongkos kirim dicatat sebagai ongkir invoice (akun 4200, "
                         "tanpa PPN).")
        if charge_rows:
            notes.append(f"{charge_rows} biaya lain (mis. jasa, biaya administrasi) menjadi baris tagihan di invoice "
                         "dengan nama dari file, jadi total invoice sama dengan file.")
        if any(row.get("total including vat", "").lower() in {"yes", "ya"} for row in rows):
            notes.append("File menyebut total sudah termasuk PPN: centang “Harga sudah termasuk PPN” bila benar.")
    else:
        rows = _sales_sheets(store, upload, notes)
        from apps.channels.status_choice import SAMPLE, sheet_guess
        order_col = ORDER_KEY
        unpriced = sum(1 for row in rows if (row.get("sku") or "").strip()
                       and sheet_guess(row.get("status") or "") != SAMPLE
                       and not (_first(row, "unit price", "harga satuan", "harga") or row.get("sales")))
        if unpriced:
            notes.append(f"{unpriced} baris tanpa Penjualan: harganya diambil dari harga jual produk di katalog "
                         "(daftar harga pelanggan bila ada) × Jumlah. Periksa totalnya sebelum membuat invoice.")
        cut = 0
        for row in rows:
            # The row's own status text travels to the paste: the page lists every status with what it becomes
            # (Penjualan, Retur, Dibatalkan / lewati) and the person may choose otherwise (status_choice.SHEET).
            status = " ".join(row.get("status", "").split())
            qty = row.get("qty", "") or "1"
            price = _first(row, "unit price", "harga satuan", "harga")
            discount = _first(row, "discount", "diskon")
            if not price and row.get("sales"):
                total, count = _number(row["sales"]), _number(qty)
                if total is not None and count and count > 0:
                    unit, over = whole_price(total, count)
                    price = _paste_number(unit)
                    if over:   # the line still comes to the file's Penjualan
                        discount = _paste_number(Decimal(str(_number(discount) or 0)) + over)
                else:
                    price = row["sales"]
            # Penjualan Bersih travels as its own column: on a marketplace sale the difference is the
            # marketplace's fee, on a mitra's or own sale a line discount (decided per invoice by parse_paste).
            net = ""
            if row.get("net sales") and row.get("sales"):
                gross_total, net_total = _number(row["sales"]), _number(row["net sales"])
                if gross_total is not None and net_total is not None and 0 <= net_total < gross_total:
                    net = _paste_number(net_total)
                    cut += 1
            address = row.get("address", "")
            place = ", ".join([address] + [x for x in (row.get("district", ""), row.get("province", ""))
                                           if x and x.lower() not in address.lower()]).strip(", ")
            out.append([(row.get(order_col) or "").strip() if order_col else "", _first(row, "customer name", "pelanggan"),
                        _first(row, "date", "tanggal"), _first(row, "due date", "jatuh tempo"),
                        _first(row, "sku", "barang"), qty, price, discount,
                        _phone(_first(row, "phone number", "telepon", "phone")), place,
                        _first(row, "sales channel", "saluran"), _first(row, "ongkir ditagih"),
                        _first(row, "ongkir", "ongkos kirim", "ongkir dibayar"), status, net])
        from apps.channels.status_choice import RETURN, SKIP
        guessed = [sheet_guess(row.get("status", "")) for row in rows]
        if guessed.count(SKIP):
            notes.append(f"{guessed.count(SKIP)} baris dengan Status selain Penjualan, Retur atau Sample (mis. Batal) "
                         "akan dilewati. Ubah di “Pilihan untuk file ini” bila perlu, lalu periksa lagi.")
        if guessed.count(SAMPLE):
            notes.append(f"{guessed.count(SAMPLE)} baris Sample: tanpa invoice; barangnya keluar dari stok sebagai "
                         "Penyesuaian stok “Sampel & promosi” (biaya 6250) pada tanggalnya.")
        if guessed.count(RETURN):
            notes.append(f"{guessed.count(RETURN)} baris Retur: penjualannya dibuat lalu langsung dibuatkan nota kredit "
                         "(barang kembali ke stok, ongkirnya tetap dicatat sebagai biaya).")
        if cut:
            notes.append(f"{cut} baris punya Penjualan Bersih di bawah Penjualan. Penjualan di marketplace (Shopee, "
                         "Tokopedia, TikTok, Lazada) dicatat penuh dan selisihnya menjadi biaya komisi marketplace (6110); "
                         "penjualan lewat mitra atau langsung memakai selisihnya sebagai diskon baris.")
        if any(row.get("ongkir") or row.get("ongkos kirim") for row in rows):
            notes.append("Ongkir dicatat sebagai biaya ongkos kirim (6700), tidak ditagihkan ke pembeli. Di marketplace "
                         "ongkir dipotong dari pencairan (Piutang marketplace); penjualan lain memakai rekening "
                         "\u201cOngkir dibayar dari\u201d.")
    if not out:
        raise ValueError("Tidak ada baris penjualan yang bisa dibaca di file ini.")
    notes = list(dict.fromkeys(notes))                 # one sheet after another may say the same thing
    return "\n".join("\t".join(_clean(cell) for cell in line) for line in out), notes


RECEIPT_COLUMNS = ["Tanggal", "Pelanggan", "No. penerimaan", "No. invoice", "Jumlah", "Metode", "Rekening", "Catatan",
    "Diskon"]


def receipt_rows(upload):
    """``(text, notes)``: rows for Impor penerimaan, every row complete (date, customer, method... repeated).

    Reads Accurate's ``sales-receipt-import-file`` (a row without customer number continues the receipt above:
    it only adds another invoice) and our template (Tanggal, Pelanggan, No. penerimaan, No. invoice, Jumlah,
    Metode, Rekening, Catatan)."""
    headers, rows = read_rows(upload)
    accurate = "payment number" in headers
    if not accurate and not {"no. invoice", "jumlah"}.issubset(headers):
        raise ValueError("Kolom wajib: Tanggal, Pelanggan, No. invoice, Jumlah. Gunakan template yang bisa diunduh "
                         "di halaman ini.")
    out, notes, discount, head = [], [], Decimal(0), {}
    for row in rows:
        if accurate:
            if row.get("customer no"):
                head = {"date": row.get("date", ""), "customer": row["customer no"], "number": row.get("number", ""),
                        "method": row.get("paying bank", ""), "bank": row.get("bank account no", ""),
                        "note": row.get("description", "")}
            invoice, value = row.get("payment number", ""), row.get("payment value", "")
            # TOTAL DISCOUNT stands on the receipt's first row (with the customer number): one per receipt.
            row_discount = _amount(row.get("total discount", "")) if row.get("customer no") else ""
            number_value = _number(row_discount) if row_discount else None
            if number_value:
                discount += Decimal(str(number_value))
            current = {**head, "discount": _paste_number(number_value) if number_value else ""}
        else:
            if row.get("pelanggan"):
                head = {"date": row.get("tanggal", ""), "customer": row["pelanggan"],
                        "number": row.get("no. penerimaan", ""), "method": row.get("metode", ""),
                        "bank": row.get("rekening", ""), "note": row.get("catatan", "")}
            invoice, value = row.get("no. invoice", ""), row.get("jumlah", "")
            current = {**head, "discount": _amount(row.get("diskon", ""))}
        if not invoice and not value:
            continue
        out.append([current.get("date", ""), current.get("customer", ""), current.get("number", ""), invoice,
                    _amount(value), current.get("method", ""), current.get("bank", ""), current.get("note", ""),
                    current.get("discount", "")])
    if discount:
        notes.append(f"Diskon pelunasan Rp{discount:,.0f} dibukukan sebagai nota kredit “Diskon pelunasan” pada "
                     "invoice yang dilunasi (penjualan dan PPN-nya berkurang).".replace(",", "."))
    if not out:
        raise ValueError("Tidak ada baris pembayaran yang bisa dibaca di file ini.")
    return "\n".join("\t".join(_clean(cell) for cell in line) for line in out), notes
