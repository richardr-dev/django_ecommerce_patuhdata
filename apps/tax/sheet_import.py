"""Turn an uploaded sheet (our template, a sales sheet kept in Excel, or Accurate's own import files) into
the rows the two bulk pages already understand: ``invoice_rows`` for Buat banyak invoice (tab separated, the
paste format) and ``receipt_rows`` for Impor penerimaan. Nothing is written here; the pages check the rows and
show what is wrong before anything is saved."""
import re
from decimal import ROUND_HALF_UP, Decimal

from django.utils import timezone

from apps.shops.models import Customer
from apps.shops.tabular import read_rows


def _clean(value):
    return re.sub(r"[\t\r\n]+", " ", value or "").strip()


def _first(row, *names):
    return next((row[n] for n in names if row.get(n)), "")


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
    """A number as the paste reads it: whole rupiah plain, cents after a comma (a dot is a thousands mark)."""
    value = round(value, 2)
    return str(int(value)) if value == int(value) else f"{value:.2f}".replace(".", ",")


# Indonesian headers of the sales sheet → the English ones the reader works with (both are accepted).
SALES_ALIASES = {
    "date": ("tanggal", "tgl", "tanggal penjualan"),
    "sku": ("kode barang", "kode produk", "sku produk"),
    "qty": ("jumlah", "kuantitas", "jumlah barang"),
    "customer name": ("nama pelanggan", "nama pembeli", "pembeli"),
    "address": ("alamat", "alamat kirim", "alamat pengiriman", "adress", "addres", "alamat lengkap"),
    "phone number": ("no. hp", "no hp", "nomor hp", "no. whatsapp", "whatsapp", "telepon", "no. telepon"),
    "district": ("kecamatan", "kota", "kabupaten/kota", "kota/kabupaten", "kecamatan/kota"),
    "province": ("provinsi",),
    "sales channel": ("saluran penjualan", "saluran", "channel", "sales chanel", "sales channels", "chanel"),
    "description": ("keterangan", "deskripsi", "catatan"),
    "sales": ("penjualan", "total penjualan", "harga jual total"),
    "net sales": ("penjualan bersih", "diterima", "net"),
    "unit price": ("harga satuan",),
    "due date": ("jatuh tempo",),
}


def _sales_headers(headers, rows):
    """Rename Indonesian headers to the English names; a header already in English is left as it is."""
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


# Month words in a sheet's name ("Agustus", "Juni-Juli", "Sep 26"): a hand-kept sales book has one sheet per month.
MONTH_WORDS = {"januari": 1, "jan": 1, "februari": 2, "feb": 2, "maret": 3, "mar": 3, "april": 4, "apr": 4,
    "mei": 5, "juni": 6, "jun": 6, "juli": 7, "jul": 7, "agustus": 8, "agu": 8, "agt": 8, "ags": 8,
    "september": 9, "sep": 9, "sept": 9, "oktober": 10, "okt": 10, "november": 11, "nov": 11, "nop": 11,
    "desember": 12, "des": 12}


def _sheet_months(title):
    return {MONTH_WORDS[w] for w in re.split(r"[^a-z]+", (title or "").lower()) if w in MONTH_WORDS}


def _header_name(value):
    """A header as the reader compares it: lower case, "(Pilih Salah Satu)" and other brackets dropped."""
    return " ".join(re.sub(r"\(.*?\)", " ", str(value or "")).lower().split())


def _sheet_date(value, months):
    """``(dd/mm/yyyy text, corrected)``. Excel on a US setting stores 3/8/26 typed for 3 August as 8 March: on a
    sheet named after its month, a date whose month is not that month but whose day is gets its day and month
    swapped back. Text dates take 24/6/26, 24/6/2026 and a doubled slash (1/9//2026)."""
    import datetime
    if isinstance(value, datetime.time):
        return "", False      # a date cell holding only 00:00: nothing was typed as the date
    if isinstance(value, datetime.datetime):
        value = value.date()
    fixed = False
    if isinstance(value, datetime.date):
        if months and value.month not in months and value.day in months:
            try:
                value, fixed = datetime.date(value.year, value.day, value.month), True
            except ValueError:
                pass
        day = value
    else:
        text, day = re.sub(r"[/.\-]+", "/", str(value or "").strip()), None
        for fmt in ("%d/%m/%Y", "%d/%m/%y"):
            try:
                day = datetime.datetime.strptime(text, fmt).date()
                break
            except ValueError:
                continue
        if day is None:
            return str(value or "").strip(), False
    shown = day.strftime("%d/%m/%Y")
    # Never guessed: a date outside the sheet's month (11/01 on the Oktober sheet) or after today (14/11/2029 from
    # dragging a cell down) stays an error on its row, so the person corrects the file.
    if months and day.month not in months:
        return f"{shown} (di luar bulan sheet)", fixed
    if day > timezone.localdate():
        return f"{shown} (belum terjadi)", fixed
    return shown, fixed


# Remarks a book writes in Ongkir or Keterangan: "Return" (the order came back), "Barang dari gudang Abshop" (sent from
# that location), "Kirim ke ABShop" (taken to a mitra or another warehouse: not a sale to a buyer, asked).
RETURN_REMARK = re.compile(r"retur", re.IGNORECASE)
FROM_REMARK = re.compile(r"\b(?:dari|di)\s*(?:gudang|gdg)\s*(.+)", re.IGNORECASE)
TO_REMARK = re.compile(r"(?:^|kirim\s*)ke\s*(?:gudang|gdg)?\s*(.+)", re.IGNORECASE)


def _remark(row, raw_fee):
    """The row's remark text: Keterangan plus any words typed in the Ongkir cell."""
    words = [row.get("description", "")] + ([raw_fee] if raw_fee and _number(raw_fee) is None else [])
    return " · ".join(w.strip() for w in words if w and w.strip())


def _workbook_sales_rows(upload):
    """Every month sheet of a hand-kept sales book (one sheet per month, title rows above the header, a hint row
    under it, merged cells over an order's items) as one list of row dicts, plus ``merges`` and notes. A sheet
    without SKU and Qty headers (a stock summary, an empty month) is left out. Rows of one merged buyer cell
    without a No. Pesanan become one invoice."""
    import io

    from openpyxl import load_workbook

    from apps.shops.tabular import MAX_BYTES, _cell
    if upload.size > MAX_BYTES:
        raise ValueError("Ukuran file maksimal 10 MB.")
    upload.seek(0)
    try:
        book = load_workbook(io.BytesIO(upload.read()), data_only=True)
    except Exception:  # noqa: BLE001 - any unreadable workbook is the same message
        raise ValueError("File Excel tidak dapat dibaca.") from None
    all_rows, merges, used, swapped, headers_seen = [], {}, [], 0, []
    for sheet in book.worksheets:
        table = [list(row) for row in sheet.iter_rows(values_only=True)]
        head_at = next((i for i, row in enumerate(table[:15]) if {"sku"} <= {_header_name(c) for c in row}
            and {_header_name(c) for c in row} & {"qty", "jumlah", "kuantitas"}), None)
        if head_at is None:
            continue
        spans = []
        for block in sheet.merged_cells.ranges:
            top, left = block.min_row - 1, block.min_col - 1
            value = table[top][left] if top < len(table) and left < len(table[top]) else None
            for r in range(top, min(block.max_row, len(table))):
                table[r].extend([None] * (block.max_col - len(table[r])))
                for c in range(left, block.max_col):
                    table[r][c] = value
            if block.max_row > block.min_row and top > head_at:
                spans.append((top, block.max_row - 1, left, block.max_col - 1))
        headers = [_header_name(h) for h in table[head_at]]
        months, start, kept = _sheet_months(sheet.title), len(all_rows), {}
        for r in range(head_at + 1, len(table)):
            cells = table[r] + [None] * (len(headers) - len(table[r]))
            row = {}
            for i, header in enumerate(headers):
                if not header:
                    continue
                if header in {"date", "tanggal", "tgl"} and cells[i] not in (None, ""):
                    row[header], fixed = _sheet_date(cells[i], months)
                    swapped += fixed
                else:
                    row[header] = _cell(cells[i])
            if not row.get("sku") and not (_first(row, "customer name", "pelanggan")
                    and _number(row.get("ongkir", "") or "")):
                continue      # the "(Pilih Salah Satu)" hint under the header, a sheet's Qty total, an empty line
            row["_sheet"], row["_row"] = sheet.title, r + 1
            kept[r] = len(all_rows)
            all_rows.append(row)
        if len(all_rows) > start:
            used.append(sheet.title)
            headers_seen.append(headers)
        for top, bottom, left, right in spans:
            covered = [kept[r] for r in range(top, bottom + 1) if r in kept]
            if len(covered) < 2:
                continue
            for c in range(left, right + 1):
                if c < len(headers) and headers[c]:
                    merges.setdefault(headers[c], []).append(covered)
    if not all_rows:
        raise ValueError("Tidak ada sheet dengan kolom SKU dan Qty/Jumlah di file ini.")
    notes = []
    if len(used) > 1:
        notes.append(f"{len(used)} sheet dibaca: {', '.join(used)}.")
    if swapped:
        notes.append(f"{swapped} tanggal tertukar hari dan bulannya oleh Excel (mis. 3 Agustus tersimpan sebagai 8 "
            "Maret) dan dibetulkan menurut nama sheet. Periksa tanggal di pratinjau.")
    merged_headers = sorted({h for hs in headers_seen for h in hs if h})
    return merged_headers, all_rows, merges, notes


def _group_merged_orders(rows, merges, order_col):
    """Item rows under one merged buyer cell are one order: when they have no No. Pesanan, they share a made-up
    one ("<sheet>-<first row>") so they become one invoice."""
    blocks = merges.get("customer name", []) or merges.get("nama pelanggan", [])
    grouped = 0
    for block in blocks:
        if order_col and any(rows[i].get(order_col) for i in block):
            continue
        ref = f"{rows[block[0]].get('_sheet', 'XLS')}-{rows[block[0]].get('_row', block[0])}"
        for index in block:
            rows[index]["_ref"] = ref
        grouped += 1
    return grouped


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
    headers, rows = read_rows(upload, merges=merges)
    notes, out = [], []
    if "item:item no" not in headers and upload.name.lower().endswith(".xlsx"):
        try:      # every month sheet of a hand-kept book; a plain one-sheet file reads the same way
            headers, rows, merges, notes = _workbook_sales_rows(upload)
        except ValueError:
            pass  # no sheet with SKU and Qty headers: the first sheet as read above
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
                    try:
                        discount = str(round(float(qty or 1) * float(price) * float(percent.replace(",", ".")) / 100))
                    except ValueError:
                        discount = ""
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
                         "dengan nama dari Accurate, jadi total invoice sama dengan Accurate.")
        if any(row.get("total including vat", "").lower() in {"yes", "ya"} for row in rows):
            notes.append("File menyebut total sudah termasuk PPN: centang “Harga sudah termasuk PPN” bila benar.")
    else:
        renamed, rows = _sales_headers(headers, rows)
        merges = {dict(zip(headers, renamed)).get(h, h): blocks for h, blocks in merges.items()}
        headers = renamed
        _split_merged(store, rows, merges, notes)
        need = {"sku", "qty"}
        if not need.issubset(headers) or not ({"customer name", "pelanggan"} & set(headers)):
            raise ValueError("Kolom wajib: Tanggal, SKU, Jumlah, Nama Pelanggan (atau Date, SKU, Qty, Customer Name). "
                             "Gunakan template yang bisa diunduh di halaman ini.")
        cut, text_fees, empty_qty, samples, unnamed = 0, 0, 0, 0, 0
        from_rows, sent_rows, unsold = [], [], []
        order_col = _order_header(headers)
        grouped = _group_merged_orders(rows, merges, order_col)
        if grouped:
            notes.append(f"{grouped} pesanan tanpa No. Pesanan dengan nama pembeli digabung (merge) di beberapa baris "
                "dijadikan satu invoice per pesanan.")
        if not order_col and len(rows) > 1:
            notes.append("Tidak ada kolom No. Pesanan: setiap baris menjadi satu invoice. Tambahkan kolom No. Pesanan "
                         "agar beberapa barang dalam satu pesanan menjadi satu invoice.")
        for row in rows:
            # The row's own status text travels to the paste: the page lists every status with what it becomes
            # (Penjualan, Retur, Dibatalkan / lewati) and the person may choose otherwise (status_choice.SHEET).
            status = " ".join(row.get("status", "").split())
            channel_text = _first(row, "sales channel", "saluran penjualan")
            if "_sheet" in row and not _first(row, "customer name", "pelanggan") and channel_text:
                row["customer name"] = f"Pembeli {channel_text}"[:120]   # a marketplace order, buyer not written
                unnamed += 1
            if status.lower().startswith("sampl"):
                samples += 1
            qty = row.get("qty", "")
            where = f"{row['_sheet']} baris {row['_row']}" if "_sheet" in row else ""
            remark = _remark(row, row.get("ongkir") or row.get("ongkos kirim") or "") if where else ""
            came_back = bool(remark and RETURN_REMARK.search(remark))
            if not qty:
                # a hand-kept book: an empty Qty is asked, never guessed; the error names the sheet and its row
                qty = f"- ({where})" if where else "1"
                empty_qty += bool(where) and not came_back
            if where:
                day = _first(row, "date", "tanggal")
                if not day:
                    row["date"] = f"kosong ({where})"          # never today's date for a sale in a book
                elif day.endswith(")"):
                    row["date"] = f"{day[:-1]} · {where})"
            from_place = ""
            if remark:
                from apps.channels.status_choice import SALE, sheet_guess
                if came_back and sheet_guess(status) == SALE and qty.startswith("- ("):
                    # "Return" with the Qty emptied: the order came back before it was a sale. Nothing sold,
                    # nothing to credit; left out (Status di file can still change it).
                    status = row["status"] = "Tidak terjual (kembali, Qty kosong)"
                    unsold.append(where)
                elif came_back and sheet_guess(status) == SALE:
                    # "Return" written beside a Sales status: the order came back. Shown as its own status in
                    # Status di file, so the person may still call it a sale.
                    status = row["status"] = "Retur (ditulis di Ongkir/Keterangan)"
                found = FROM_REMARK.search(remark)
                if found:
                    from_place = found.group(1).split("·")[0].strip(" .,")
                    from_rows.append(where)
                elif TO_REMARK.search(remark) and not RETURN_REMARK.search(remark):
                    sent_rows.append(f"{where} ({remark})")
            for fee_col in ("ongkir", "ongkos kirim"):
                if row.get(fee_col) and _number(row[fee_col]) is None:
                    row[fee_col] = ""                     # "Ke Gudang AB Shop": a remark, not an amount
                    text_fees += 1
            price = _first(row, "unit price", "harga satuan", "harga")
            if not price and row.get("sales"):
                total, count = _number(row["sales"]), _number(qty)
                price = _paste_number(total / count) if total is not None and count else row["sales"]
            discount = _first(row, "discount", "diskon")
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
            out.append([((row.get(order_col) or "").strip() if order_col else "") or row.get("_ref", ""),
                        _first(row, "customer name", "pelanggan"),
                        _first(row, "date", "tanggal"), _first(row, "due date", "jatuh tempo"),
                        _first(row, "sku", "barang"), qty, price, discount,
                        _first(row, "phone number", "telepon", "phone"), place,
                        _first(row, "sales channel", "saluran"), _first(row, "ongkir ditagih"),
                        _first(row, "ongkir", "ongkos kirim", "ongkir dibayar"), status, net, from_place])
        from apps.channels.status_choice import RETURN, SKIP, sheet_guess
        guessed = [sheet_guess(row.get("status", "")) for row in rows]
        if guessed.count(SKIP):
            notes.append(f"{guessed.count(SKIP)} baris dengan Status selain Sales atau Retur (mis. Batal) akan dilewati. "
                         "Ubah di “Status di file” bila perlu, lalu periksa lagi.")
        if guessed.count(RETURN):
            notes.append(f"{guessed.count(RETURN)} baris Retur: penjualannya dibuat lalu langsung dibuatkan nota kredit "
                         "(barang kembali ke stok, ongkirnya tetap dicatat sebagai biaya).")
        if unsold:
            notes.append(f"{len(unsold)} baris bertuliskan Return dengan Qty kosong ({'; '.join(unsold)}): dianggap "
                "tidak terjual, tidak dijadikan invoice dan stok tidak berubah. Bila barangnya sempat terjual lalu "
                "kembali, isi Qty-nya: baris itu dicatat sebagai penjualan lalu nota kredit (barang kembali ke stok).")
        if from_rows:
            from .invoice_batch import warehouse_for
            places = sorted({line[15] for line in out if line[15]})
            missing = [p for p in places if warehouse_for(store, p) is None]
            notes.append(f"{len(from_rows)} baris dikirim dari gudang lain ({', '.join(places)}): stoknya diambil dari "
                "gudang itu." + (f" Gudang {', '.join(missing)} belum ada di Persediaan › Gudang, jadi barang ini "
                "diambil dari gudang yang dipilih di halaman ini; buat gudangnya dulu bila stoknya dicatat terpisah."
                if missing else ""))
        if sent_rows:
            shown = "; ".join(sent_rows[:8]) + (f"; dan {len(sent_rows) - 8} lagi" if len(sent_rows) > 8 else "")
            notes.append(f"{len(sent_rows)} baris bertuliskan kirim ke gudang/mitra lain: {shown}. Baris ini tetap "
                "dicatat sebagai penjualan. Bila barangnya hanya dipindah (belum terjual ke pembeli), hapus barisnya "
                "dan catat lewat Kelola stok › Pindah gudang, atau kirim ke mitra di menu Mitra.")
        if unnamed:
            notes.append(f"{unnamed} baris marketplace tanpa nama pembeli dicatat atas nama “Pembeli <saluran>” (mis. "
                "Pembeli Tokopedia ABShop), satu invoice per baris.")
        if text_fees:
            notes.append(f"{text_fees} sel Ongkir berisi tulisan, bukan angka (mis. “Ke Gudang AB Shop”): tidak "
                "dicatat sebagai biaya ongkir.")
        if empty_qty:
            notes.append(f"{empty_qty} baris tanpa Qty: isi jumlahnya di file (tidak ditebak 1).")
        if samples:
            notes.append(f"{samples} baris berstatus Sample bukan penjualan dan tidak dijadikan invoice. Catat barang "
                "keluar itu lewat Persediaan › Penyesuaian stok dengan alasan Sampel (akun 6250).")
        if not any(row.get("sales") or row.get("unit price") for row in rows):
            notes.append("File tidak punya kolom harga (Penjualan / Harga satuan): setiap barang memakai daftar harga "
                "pelanggan, atau harga jual di katalog. Periksa harga di pratinjau.")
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


CURRENT_STOCK = ("current stock", "stok akhir", "stock akhir", "sisa stok", "stok sekarang")
OPENING_STOCK = ("stock awal", "stok awal")


def book_stock(upload):
    """The stock sheet of a hand-kept book ("Sales Nov": SKU, Size, Stock Awal 1/11/26, Current Stock, sales per day):
    ``{"sheet", "rows": [[sku, opening, current]]}``, or None when the file has no such sheet. Read only to compare
    with the system (``invoice_batch.book_stock_check``); nothing is booked from it."""
    import io

    from openpyxl import load_workbook
    if not upload.name.lower().endswith(".xlsx"):
        return None
    upload.seek(0)
    try:
        book = load_workbook(io.BytesIO(upload.read()), data_only=True, read_only=True)
    except Exception:  # noqa: BLE001 - the sales rows were read already; a stock sheet is optional
        return None
    for sheet in book.worksheets:
        table = [list(row) for row in sheet.iter_rows(values_only=True)]
        for at, row in enumerate(table[:15]):
            headers = [_header_name(c) for c in row]
            if "sku" not in headers or {"qty", "jumlah"} & set(headers):
                continue
            current = next((i for i, h in enumerate(headers) if h in CURRENT_STOCK), None)
            opening = next((i for i, h in enumerate(headers) if any(h.startswith(w) for w in OPENING_STOCK)), None)
            if current is None:
                continue
            sku_at, rows = headers.index("sku"), []
            for cells in table[at + 1:]:
                cells = cells + [None] * (len(headers) - len(cells))
                sku = str(cells[sku_at] or "").strip()
                now = _number(str(cells[current])) if cells[current] is not None else None
                if not sku or now is None:
                    continue
                start = _number(str(cells[opening])) if opening is not None and cells[opening] is not None else None
                rows.append([sku, _paste_number(start) if start is not None else "", _paste_number(now)])
            if rows:
                return {"sheet": sheet.title, "rows": rows}
    return None
