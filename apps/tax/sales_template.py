"""The standard sales template (``template-penjualan.xlsx``) for Impor penjualan dari Excel, and the check an uploaded sales
sheet must pass.

The template is the standard, not a suggestion: a company fills it in and uploads it, and every invoice, stock
movement, HPP and journal lands in place. So the workbook stops wrong data while it is typed (SKU and Saluran picked
from lists made from the company's own catalog and mitra, Status from four words, real date cells, Jumlah a whole
number, amounts numbers), and ``check`` refuses a file that is not complete, naming each row to fix, before
anything is planned. The sheet "Penjualan" starts empty (examples sit on "Petunjuk"), so an example is never
invoiced by accident.
"""
import datetime
import io
import re
from decimal import Decimal

from django.utils import timezone

# The columns by their names in this module; the file writes them lower case with "_" for a space (``snake``):
# tanggal, no_pesanan, sku, jumlah, nama_pelanggan... The upload reads both ways.
TITLES = ["Tanggal", "No. Pesanan", "SKU", "Jumlah", "Nama Pelanggan", "No. HP", "Alamat", "Kecamatan", "Provinsi",
          "Saluran Penjualan", "Status", "Penjualan", "Penjualan Bersih", "Ongkir"]


def snake(title):
    """"No. Pesanan" → "no_pesanan", "Nama Pelanggan" → "nama_pelanggan": the header the file shows."""
    return "_".join(re.sub(r"[^a-z0-9 ]", "", title.lower()).split())


HEAD = [snake(title) for title in TITLES]
REQUIRED = {"Tanggal", "SKU", "Jumlah", "Nama Pelanggan", "Saluran Penjualan"}
STATUSES = ["Penjualan", "Retur", "Sample", "Batal"]
MARKETPLACES = ["Shopee", "Tokopedia", "TikTok Shop", "Lazada"]
OTHER_CHANNELS = ["Langsung", "WhatsApp", "Website", "Toko offline"]
ROWS = 2000            # rows formatted and validated on the Penjualan sheet
WIDTHS = [12, 20, 20, 8, 24, 16, 44, 18, 18, 24, 12, 14, 16, 11]

HELP = [
    ("Cara pakai", ("Lihat sheet Contoh dulu: setiap kasus (pesanan marketplace, penjualan langsung tanpa nomor, "
     "mitra, retur, batal, sampel) dengan penjelasannya; sheet Contoh tidak pernah diimpor. Isi sheet Penjualan: satu baris "
     "per barang. Kolom berwarna biru tua wajib diisi. SKU, Saluran "
     "Penjualan dan Status dipilih dari daftar. Boleh satu sheet per bulan (salin sheet Penjualan, beri nama "
     "bulannya, judul kolomnya tetap): semua sheet dibaca sekaligus. Simpan, lalu unggah di Penjualan › Buat baru › Impor penjualan "
     "dari Excel, tekan Periksa, lalu Buat. Invoice, stok keluar, HPP dan jurnal dibuat sekaligus.")),
    ("Tanggal *", ("Tanggal penjualan, diketik hari/bulan/tahun, mis. 12/10/2026 untuk 12 Oktober 2026 (24/6/26 juga "
     "boleh). Kolom ini berformat teks supaya Excel tidak menukar hari dan bulan. Tidak boleh setelah hari ini.")),
    ("No. Pesanan", ("Nomor pesanan (Shopee, Tokopedia, nota sendiri). Barang dengan nomor yang sama menjadi satu "
     "invoice; tulis nomornya di setiap baris barang. Boleh kosong (mis. penjualan TV atau langsung): baris tanpa "
     "nomor digabung per tanggal, pelanggan dan saluran menjadi satu invoice bernomor AUTO-…. Nomor yang sudah punya "
     "invoice dilewati saat diunggah lagi, jadi file yang sama aman diunggah dua kali.")),
    ("SKU *", ("Pilih dari daftar (sheet Daftar SKU: produk dan setiap ukuran/warna). SKU yang belum ada: tambahkan "
     "produknya dulu, lalu unduh template lagi.")),
    ("Jumlah *", "Jumlah barang, bilangan bulat 1 ke atas."),
    ("Nama Pelanggan *", ("Nama pembeli. Nama baru ditambahkan ke Pelanggan. Pembeli marketplace yang namanya "
     "disembunyikan: tulis mis. Pembeli Tokopedia.")),
    ("No. HP, Alamat, Kecamatan, Provinsi", ("Opsional. Disimpan di pelanggan baru dan dicetak di invoice. Pelanggan "
     "lama dikenali dari No. HP (0812…, 62812… atau +62 812… sama saja).")),
    ("Saluran Penjualan *", ("Pilih dari daftar. Shopee, Tokopedia, TikTok Shop, Lazada: dibayar lewat marketplace "
     "(Piutang marketplace). Nama mitra (mis. Shopee ABShop): penjualan dicatat atas mitra itu, dengan "
     "Harga mitra produk bila kolom Penjualan kosong (lihat kolom Harga mitra di Daftar SKU). Langsung, "
     "WhatsApp, Website, Toko offline: penjualan sendiri.")),
    ("Status", ("Pilih dari daftar. Penjualan: dibuat invoice. Retur: invoice lalu nota kredit, barang kembali ke stok. "
     "Sample: barang diberikan gratis (sampel, endorse, hadiah): tidak ada invoice, stoknya keluar sebagai Penyesuaian "
     "stok dan nilainya menjadi biaya sampel & promosi; kolom Penjualan diabaikan. Batal: dilewati (tidak ada "
     "invoice, stok tidak berubah). Kosong = Penjualan. Tulisan lain tetap boleh: saat Periksa Anda memilih jadi "
     "apa.")),
    ("Penjualan", ("Total harga jual baris itu sebelum potongan (harga satuan = Penjualan ÷ Jumlah). Boleh kosong: "
                   "harga jual produk di katalog (atau daftar harga pelanggan) × Jumlah dipakai.")),
    ("Penjualan Bersih", ("Opsional. Yang diterima setelah potongan marketplace atau mitra. Di marketplace selisihnya "
     "dicatat sebagai biaya komisi; di mitra atau penjualan sendiri sebagai diskon baris.")),
    ("Ongkir", ("Opsional. Ongkos kirim yang dibayar perusahaan, sekali per pesanan (baris pertama). Dicatat sebagai "
     "biaya, tidak ditagihkan ke pembeli.")),
    ("Stok", ("Barang yang dijual harus ada stoknya (lihat kolom Stok di Daftar SKU), kecuali Stok minus diizinkan. "
     "Catat stok awal atau penerimaan barang dulu.")),
]
EXAMPLE_SHEET = "Contoh"          # skipped by the upload, so an example is never invoiced
SAMPLE_SKUS = ["M2601-41-Black", "W2601-38-White", "M2601-45-Black"]


def examples(store, catalog=None, channels=None):
    """``[(row, explanation)]`` showing every case the template takes, with the company's own SKUs and channels
    where it has them (so the example reads like its own sales): a marketplace order of two items with Penjualan
    Bersih and ongkir, an own sale without No. Pesanan and without Penjualan (grouped, priced from the catalog), a
    mitra's sale, a Retur and a Batal."""
    rows_ = catalog if catalog is not None else catalog_rows(store)
    own = [(row[0], row[2]) for row in rows_][:3] or [(sku, None) for sku in SAMPLE_SKUS]
    skus = [own[i % len(own)] for i in range(3)]     # its own SKUs only, repeated when it has fewer than three
    channels = channels if channels is not None else channel_choices(store)
    mitra = next((c for c in channels if c not in MARKETPLACES + OTHER_CHANNELS and " " in c and
                  c.split(" ", 1)[0] in MARKETPLACES), None)
    today = timezone.localdate()
    day = lambda n: (today - datetime.timedelta(days=n)).strftime("%d/%m/%Y")
    stamp = (today - datetime.timedelta(days=6)).strftime("%y%m%d")
    (one, p1), (two, p2), (three, p3) = skus

    def price(each, qty=1):
        """The example's Penjualan: the SKU's own selling price × Jumlah (a sample price for an empty catalog)."""
        return int(Decimal(each if each else 998000) * qty)

    def net(amount):
        return int(amount * 9 / 10)       # Penjualan Bersih: an example cut of 10%

    rows = [
        ([day(6), f"{stamp}1ABCDE", one, 1, "Budi Santoso", "081234567890", "Jl. Pakan Dalam No. 29", "Daha Utara",
          "Kalimantan Selatan", "Shopee", "Penjualan", price(p1), net(price(p1)), 18500],
         ("Pesanan Shopee berisi 2 barang: No. Pesanan sama di kedua baris = satu invoice. Penjualan Bersih = yang "
         "diterima setelah potongan Shopee (selisihnya jadi biaya komisi). Ongkir ditulis sekali, di baris pertama.")),
        ([day(6), f"{stamp}1ABCDE", two, 1, "Budi Santoso", "", "", "", "", "Shopee", "Penjualan", price(p2),
          net(price(p2)), ""], "Barang kedua dari pesanan Shopee yang sama."),
        ([day(5), "", one, 2, "Ibu Sari", "081298765432", "Jl. Cut Mutia No. 42", "Teluk Betung", "Lampung",
          "Langsung", "", "", "", ""],
         ("Penjualan langsung tanpa No. Pesanan, Status dan Penjualan: Status kosong = Penjualan, harga diambil dari "
         "harga jual produk × Jumlah.")),
        ([day(5), "", three, 1, "Ibu Sari", "", "", "", "", "Langsung", "Penjualan", "", "", ""],
         "Pembeli, tanggal dan saluran sama dengan baris di atas, tanpa No. Pesanan: digabung jadi satu invoice."),
        ([day(4), "NOTA-0012", two, 3, "CV Maju Jaya", "", "Jl. Gatot Subroto No. 31", "Comal", "Jawa Tengah",
          mitra or "WhatsApp", "Penjualan", "" if mitra else price(p2, 3), "", ""],
         (f"Penjualan lewat mitra ({mitra.split(' ', 1)[1]}) tanpa kolom Penjualan: harganya diambil dari Harga "
          "mitra produk (atau ukurannya), dicatat atas mitra itu dan masuk rekening mitra. Bila kolom Penjualan "
          "diisi, harga itu yang dipakai." if mitra else "Penjualan lewat WhatsApp dengan nomor nota sendiri.")),
        ([day(3), f"{stamp}2FGHIJ", three, 1, "Dewi", "", "", "", "", "Shopee", "Retur", price(p3), "", ""],
         "Barang kembali: invoice dibuat lalu nota kredit, barang masuk stok lagi."),
        ([day(2), f"{stamp}3KLMNO", one, 1, "Andi", "", "", "", "", "Shopee", "Batal", price(p1), "", ""],
         "Pesanan batal: dilewati, tidak ada invoice dan stok tidak berubah."),
        ([day(1), "SAMPEL-001", two, 1, "Rina (endorse)", "081377770001", "", "", "", "Langsung", "Sample", "", "", ""],
         ("Barang diberikan gratis (sampel, endorse, hadiah): tidak ada invoice. Stoknya keluar sebagai Penyesuaian "
          "stok dan nilainya menjadi biaya sampel & promosi. Penjualan dikosongkan.")),
    ]
    return rows


def channel_choices(store):
    """What Saluran Penjualan offers: the marketplaces, the company's own channels, each mitra, and each mitra on
    each marketplace ("Shopee ABShop"), since a mitra sale is recognised by the mitra's name in the text."""
    from apps.settlements.models import ConsignmentPartner
    partners = list(ConsignmentPartner.objects.filter(store=store, is_active=True).order_by("name")
        .values_list("name", flat=True))
    return MARKETPLACES + OTHER_CHANNELS + partners + [f"{m} {p}" for p in partners for m in MARKETPLACES]


def catalog_rows(store):
    """``[(sku, name, price, stock)]`` the SKU list offers: products without sizes and every active size."""
    from apps.catalog.models import Product, annotate_stock_shown, with_owed
    out = []
    products = list(annotate_stock_shown(Product.objects.filter(store=store, is_active=True).exclude(sku=""))
        .prefetch_related("variants").order_by("name"))
    with_owed(store, [v for product in products for v in product.variants.all()])
    for product in products:
        sizes = [v for v in product.variants.all() if v.is_active and v.sku]
        if sizes:
            out.extend((v.sku, f"{product.name} · {v.name}", v.effective_price, v.stock_shown) for v in sizes)
        else:
            out.append((product.sku, product.name, product.price, product.stock_shown))
    return out


def mitra_columns(store):
    """``(names, {sku: [price per mitra]})`` for Daftar SKU: what each active mitra pays per SKU when the row has no
    Penjualan, in the order of ``settlements.pricing.partner_price`` (the mitra's own price, else the size's Harga
    mitra, else the product's; None = retail). Two queries, whatever the catalog size."""
    from apps.catalog.models import Product
    from apps.settlements.models import ConsignmentPartner, PartnerProductPrice
    partners = list(ConsignmentPartner.objects.filter(store=store, is_active=True).order_by("name"))
    if not partners:
        return [], {}
    own = {(row.partner_id, row.product_id): row.price
        for row in PartnerProductPrice.objects.filter(partner__in=partners)}
    prices = {}
    products = Product.objects.filter(store=store, is_active=True).exclude(sku="").prefetch_related("variants")
    for product in products:
        sizes = [v for v in product.variants.all() if v.is_active and v.sku]
        for sku, general in ([(v.sku, v.ab_shop_price if v.ab_shop_price is not None else product.ab_shop_price)
                              for v in sizes] or [(product.sku, product.ab_shop_price)]):
            prices[sku] = [own.get((partner.pk, product.pk), general) for partner in partners]
    return [partner.name for partner in partners], prices


def build(store):
    """The template as ``.xlsx`` bytes."""
    from openpyxl import Workbook
    from openpyxl.comments import Comment
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter
    from openpyxl.worksheet.datavalidation import DataValidation

    book = Workbook()
    sheet = book.active
    sheet.title = "Penjualan"
    sheet.append(HEAD)
    required_fill, optional_fill = PatternFill("solid", fgColor="0B6FB8"), PatternFill("solid", fgColor="BFE8FB")
    helps = {name.rstrip(" *"): text for name, text in HELP}
    for cell, title in zip(sheet[1], TITLES, strict=True):
        required = title in REQUIRED
        cell.font = Font(bold=True, color="FFFFFF" if required else "012441")
        cell.fill = required_fill if required else optional_fill
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        text = helps.get(title) or next((t for n, t in HELP if title in n), "")
        cell.comment = Comment(("Wajib. " if required else "Opsional. ") + text, "Patuhdata", width=320, height=140)
    for index, width in enumerate(WIDTHS, start=1):
        sheet.column_dimensions[sheet.cell(1, index).column_letter].width = width
    sheet.row_dimensions[1].height = 30
    column = {name: sheet.cell(1, i + 1).column_letter for i, name in enumerate(TITLES)}
    for row in range(2, ROWS + 2):
        # Tanggal is text on purpose: an Excel set to month/day would turn a typed 12/10/2026 into 10 December;
        # as text it stays what was typed and the upload reads it day/month/year.
        for name in ("Tanggal", "No. Pesanan", "SKU", "No. HP"):
            sheet[f"{column[name]}{row}"].number_format = "@"
        for name in ("Penjualan", "Penjualan Bersih", "Ongkir"):
            sheet[f"{column[name]}{row}"].number_format = "#,##0"
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = f"A1:{column['Ongkir']}1"

    lists = book.create_sheet("Daftar SKU")
    mitra_names, mitra_prices = mitra_columns(store)
    lists.append(["SKU", "Nama barang", "Harga jual", "Stok sekarang"] + [f"Harga mitra {n}" for n in mitra_names])
    catalog = catalog_rows(store)
    for sku, name, price, stock in catalog:
        lists.append([sku, name, float(price or 0), stock] + [float(p) if p is not None else "harga jual"
            for p in mitra_prices.get(sku, [None] * len(mitra_names))])
    for cell in lists[1]:
        cell.font, cell.fill = Font(bold=True, color="012441"), optional_fill
    for index in range(4 + len(mitra_names)):
        lists.column_dimensions[get_column_letter(index + 1)].width = (24, 44, 14, 14)[index] if index < 4 else 20
    for row in range(2, len(catalog) + 2):
        for index in [3] + list(range(5, 5 + len(mitra_names))):
            lists.cell(row=row, column=index).number_format = "#,##0"
    lists.freeze_panes = "A2"

    choices = book.create_sheet("Pilihan")
    choices.append(["Saluran Penjualan", "Status"])
    channels = channel_choices(store)
    for i in range(max(len(channels), len(STATUSES))):
        choices.append([channels[i] if i < len(channels) else None, STATUSES[i] if i < len(STATUSES) else None])
    for cell in choices[1]:
        cell.font, cell.fill = Font(bold=True, color="012441"), optional_fill
    choices.column_dimensions["A"].width, choices.column_dimensions["B"].width = 28, 14

    def check(rule, name, title, message):
        rule.error, rule.errorTitle, rule.prompt, rule.promptTitle = message, title, message, name
        rule.showErrorMessage = rule.showInputMessage = True
        sheet.add_data_validation(rule)
        rule.add(f"{column[name]}2:{column[name]}{ROWS + 1}")

    # A real date (Excel may turn 12/10/2026 into one: its length is the serial's 5 digits) or text d/m/y of 6-10
    # characters; a warning the person may override, never a wall that stops the entry.
    first = f"{column['Tanggal']}2"
    check(DataValidation(type="custom", formula1=f"OR(ISNUMBER({first}),AND(LEN({first})>=6,LEN({first})<=10))",
              errorStyle="warning"),
          "Tanggal", "Tanggal tidak biasa", "Ketik hari/bulan/tahun, mis. 12/10/2026 untuk 12 Oktober 2026.")
    if catalog:
        check(DataValidation(type="list", formula1=f"='Daftar SKU'!$A$2:$A${len(catalog) + 1}"), "SKU",
              "SKU tidak ada", "Pilih SKU dari daftar (sheet Daftar SKU). SKU baru: tambahkan produknya dulu.")
    check(DataValidation(type="whole", operator="greaterThanOrEqual", formula1="1"), "Jumlah",
          "Jumlah tidak benar", "Isi jumlah barang, bilangan bulat 1 ke atas.")
    check(DataValidation(type="list", formula1=f"=Pilihan!$A$2:$A${len(channels) + 1}"), "Saluran Penjualan",
          "Saluran tidak ada", "Pilih saluran dari daftar. Mitra baru: daftarkan di Mitra, lalu unduh template lagi.")
    # A warning, never a wall: another word is still read, and the page asks what it becomes.
    check(DataValidation(type="list", formula1=f"=Pilihan!$B$2:$B${len(STATUSES) + 1}", errorStyle="warning"),
          "Status", "Status di luar daftar", "Pilih Penjualan, Retur, Sample atau Batal. Kosong = Penjualan.")
    for name in ("Penjualan", "Penjualan Bersih", "Ongkir"):
        check(DataValidation(type="decimal", operator="greaterThanOrEqual", formula1="0"), name,
              "Angka tidak benar", "Isi angka rupiah tanpa titik atau Rp, 0 ke atas.")

    sample = book.create_sheet(EXAMPLE_SHEET, 1)
    sample.append(HEAD + ["penjelasan_contoh"])
    for row, why in examples(store, catalog, channels):
        sample.append(row + [why])
    for cell in sample[1]:
        cell.font, cell.fill = Font(bold=True, color="012441"), optional_fill
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    for index, width in enumerate(WIDTHS + [70], start=1):
        sample.column_dimensions[sample.cell(1, index).column_letter].width = width
    for row in sample.iter_rows(min_row=2):
        row[-1].alignment = Alignment(wrap_text=True, vertical="top")
        for name in ("Penjualan", "Penjualan Bersih", "Ongkir"):
            row[TITLES.index(name)].number_format = "#,##0"
    sample.freeze_panes = "A2"
    sample.sheet_properties.tabColor = "BFE8FB"

    guide = book.create_sheet("Petunjuk")
    guide.append(["Kolom", "Isi"])
    for name, text in HELP:            # the column names as the file writes them: "nama_pelanggan *"
        shown = name if name == "Cara pakai" else ", ".join(
            snake(part.rstrip(" *")) + (" *" if part.endswith("*") else "") for part in name.split(", "))
        guide.append([shown, text])
    for cell in guide[1]:
        cell.font, cell.fill = Font(bold=True, color="012441"), optional_fill
    for row in guide.iter_rows(min_row=2, max_row=len(HELP) + 1):
        row[1].alignment = Alignment(wrap_text=True, vertical="top")
    guide.column_dimensions["A"].width, guide.column_dimensions["B"].width = 30, 110
    buffer = io.BytesIO()
    book.save(buffer)
    return buffer.getvalue()


# The upload check -----------------------------------------------------------------------------------------------

SHOWN = 20


class TemplateProblems(ValueError):
    """The rows to fix, one text each ("Baris 15: SKU kosong"), so the page can list them one under another."""

    def __init__(self, message, problems):
        super().__init__(message)
        self.problems = problems


def _date(text):
    """Day/month/year as the template asks, also with a two-digit year (24/6/26) or a doubled separator
    (16//8/2026); never month/day."""
    from apps.accounting.opening_paste import parse_date
    found = re.fullmatch(r"\s*(\d{1,2})\s*[/.-]+\s*(\d{1,2})\s*[/.-]+\s*(\d{4}|\d{2})\s*", text or "")
    if found:
        day, month, year = (int(part) for part in found.groups())
        try:
            return datetime.date(year + 2000 if year < 100 else year, month, day)
        except ValueError:
            return None
    return parse_date(text or "")


def _whole(text):
    text = (text or "").strip()
    if re.fullmatch(r"\d+(?:[.,]0+)?", text):
        value = int(re.split(r"[.,]", text)[0])
        return value if value >= 1 else None
    return None


def _number_or_blank(text):
    from .sheet_import import _number
    text = (text or "").strip()
    return True if not text else _number(text) is not None and _number(text) >= 0


def is_sales_row(row):
    """A row naming an item, a date or a buyer, or an ongkir of a numbered order. Anything else under the titles is
    not a sale: a hint line (the list of channels to pick from) or a total row (only a sum under Jumlah)."""
    def filled(key):
        return bool((row.get(key) or "").strip())
    return (any(filled(key) for key in ("sku", "date", "customer name"))
            or (filled("no. pesanan") and (filled("ongkir") or filled("ongkos kirim"))))


def check(rows, labels):
    """Refuse a sales sheet that does not follow the template: ``ValueError`` listing every row that misses a
    required cell or holds a value the template would not accept. ``rows`` are the reader's dicts with English keys
    (``sheet_import._sales_headers``), ``labels`` where each row is ("Baris 15", "Sheet Agustus baris 15"). The
    status is not checked here: the page lists every status found and the person chooses what each becomes. A row
    with no SKU but an Ongkir is the order's ongkir on its own row and needs nothing else."""
    problems, today = [], timezone.localdate()
    for label, row in zip(labels, rows):
        sku = (row.get("sku") or "").strip()
        if not sku and not (row.get("date") or "").strip() and (row.get("ongkir") or row.get("ongkos kirim")):
            continue
        wrong = []
        day = _date(row.get("date", ""))
        if not (row.get("date") or "").strip():
            wrong.append("Tanggal kosong")
        elif day is None:
            wrong.append(f"Tanggal “{row['date']}” tidak terbaca (pakai hari/bulan/tahun)")
        elif day > today:
            wrong.append(f"Tanggal {day:%d/%m/%Y} belum terjadi")
        elif day < datetime.date(2000, 1, 1):
            wrong.append(f"Tanggal {day:%d/%m/%Y} tidak masuk akal")
        if not sku:
            wrong.append("SKU kosong")
        if _whole(row.get("qty", "")) is None:
            wrong.append("Jumlah kosong" if not (row.get("qty") or "").strip()
                         else f"Jumlah “{row['qty']}” bukan bilangan bulat 1 ke atas")
        if not (row.get("customer name") or "").strip():
            wrong.append("Nama Pelanggan kosong")
        if not (row.get("sales channel") or "").strip():
            wrong.append("Saluran Penjualan kosong")
        for key, label_ in (("sales", "Penjualan"), ("unit price", "Harga satuan"), ("net sales", "Penjualan Bersih")):
            if not _number_or_blank(row.get(key, "")):
                wrong.append(f"{label_} “{row[key]}” bukan angka")
        if wrong:
            problems.append(f"{label}: " + ", ".join(wrong))
    if problems:
        shown = "; ".join(problems[:SHOWN]) + (f"; dan {len(problems) - SHOWN} baris lain" if len(problems) > SHOWN
                                               else "")
        raise TemplateProblems(f"File belum sesuai template, tidak ada yang dibuat. Perbaiki {len(problems)} baris "
                               f"lalu unggah lagi: {shown}.", problems)

