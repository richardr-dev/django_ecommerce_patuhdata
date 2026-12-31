"""Our own import templates: one Excel workbook per import, laid out the same way for every one of them.

Each workbook has the import's own sheet first (titles in row 1, empty below: the upload reads the first sheet), then
"Contoh" (filled examples, never read) and "Petunjuk" (what each column means, which are required, the rules). Titles
of required columns are dark blue, optional ones ice blue, each with a comment; columns that must stay as typed (SKU,
NPWP, phone, dates) are text, amounts carry a thousands format. ``?format=csv`` still gives the plain header + examples
for people without Excel.

A new import adds a ``Template`` to ``TEMPLATES`` and points its download at ``merchant-import-template`` (or a named
URL that calls ``download``). The column titles are the ones its reader expects, so nothing in the readers changes."""
import csv
import io
from dataclasses import dataclass, field

from django.conf import settings
from django.http import HttpResponse

VERSION = "2026.12"
DATA_ROWS = 2000
PRIMARY, ICE, INK, FROST = "0B6FB8", "BFE8FB", "012441", "EAF7FE"


@dataclass
class Column:
    title: str
    note: str
    required: bool = False
    kind: str = ""            # "text" (kept as typed), "money", "number", "date" (typed d/m/yyyy, kept as text)
    width: int = 16


@dataclass
class Template:
    key: str
    title: str                # "Supplier": the workbook is "Template Supplier · Patuhdata"
    sheet: str                # the first sheet, the one the upload reads
    filename: str             # without extension
    permission: str
    intro: str
    columns: list
    examples: list
    rules: list = field(default_factory=list)
    paste: bool = False       # the page takes pasted rows: the Petunjuk says to copy them, not to upload the file


def _c(title, note, required=False, kind="", width=16):
    return Column(title, note, required, kind, width)


SUPPLIERS = Template("suppliers", "Supplier", "Supplier", "template-supplier", "books.edit",
    "Satu baris per supplier. Supplier yang sudah ada (kode atau nama sama) diperbarui, tidak dobel; sel kosong "
    "tidak menghapus data yang tersimpan.",
    [_c("kode_supplier", "Kode supplier Anda, mis. SUP-001. Tagihan yang diimpor menyebut supplier dengan kode ini.",
        kind="text"),
     _c("nama", "Nama supplier.", True, width=28),
     _c("kontak", "Nama orang yang dihubungi."),
     _c("telepon", "Telepon / WhatsApp.", kind="text"),
     _c("email", "Alamat email.", width=24),
     _c("alamat", "Alamat supplier.", width=32),
     _c("npwp", "NPWP 16 digit (15 digit lama juga boleh).", kind="text", width=20),
     _c("termin_hari", "Termin pembayaran dalam hari, mis. 30. Jatuh tempo tagihan dihitung dari sini.", kind="number"),
     _c("catatan", "Catatan bebas.", width=24)],
    [["SUP-001", "PT Sumber Kulit Jaya", "Pak Hendra", "0215551234", "order@sumberkulit.co.id",
      "Jl. Industri 8, Tangerang", "0123456789012345", 30, "Bahan kulit"],
     ["SUP-002", "CV Kardus Makmur", "", "081311112222", "", "Jl. Raya Bogor 21, Depok", "", 14, "Kemasan"]],
    ["Satu baris salah: tidak ada yang tersimpan, baris itu disebut di layar."])

CUSTOMERS = Template("customers", "Pelanggan", "Pelanggan", "template-pelanggan", "customers.edit",
    "Satu baris per pelanggan. Pelanggan yang sudah ada (nomor, telepon, atau nama sama) diperbarui, tidak dobel.",
    [_c("nomor_pelanggan", "Nomor pelanggan Anda. Kosong: dibuatkan otomatis, PLG-00001 dst.", kind="text"),
     _c("nama", "Nama pelanggan.", True, width=26),
     _c("perusahaan", "Nama perusahaan (pelanggan B2B).", width=24),
     _c("telepon", "Telepon / WhatsApp. Nomor yang sama diperbarui, tidak dobel.", kind="text"),
     _c("email", "Alamat email.", width=24),
     _c("alamat", "Alamat tagihan / pengiriman.", width=32),
     _c("npwp", "NPWP / NIK 16 digit (NPWP lama 15 digit juga boleh).", kind="text", width=20),
     _c("termin_hari", "Termin pembayaran dalam hari, mis. 30.", kind="number"),
     _c("batas_kredit", "Batas piutang. Kosong: tanpa batas.", kind="money"),
     _c("tag", "Label dipisah koma, mis. reseller, vip.")],
    [["C-0001", "Budi Santoso", "", "081234567890", "budi@contoh.com", "Jl. Merdeka 10, Bandung", "", "", "",
      "pelanggan"],
     ["C-0002", "Toko Maju Jaya", "PT Maju Jaya", "021555123", "kantor@majujaya.co.id", "Jl. Sudirman 5, Jakarta",
      "0123456789012345", 30, 5000000, "reseller, vip"]],
    ["Satu baris salah: tidak ada yang tersimpan, baris itu disebut di layar."])

BILLS = Template("bills", "Tagihan pembelian", "Tagihan", "template-tagihan-pembelian", "books.edit",
    "Satu baris per barang atau biaya. Baris dengan No. tagihan dan supplier yang sama menjadi satu tagihan.",
    [_c("No. tagihan", "Nomor tagihan dari supplier.", True, "text", 16),
     _c("Supplier", "Nama atau kode supplier. Supplier baru ditambahkan.", True, width=26),
     _c("Tanggal", "Tanggal tagihan, 31/12/2026. Baris lanjutan tagihan yang sama boleh kosong.", True, "date", 12),
     _c("Jatuh tempo", "31/12/2026. Kosong: dari termin supplier.", kind="date", width=12),
     _c("SKU", "SKU barang (masuk stok), atau keterangan biaya (ke akun biaya yang dipilih di halaman).", True,
        "text", 26),
     _c("Jumlah", "Jumlah unit.", True, "number", 9),
     _c("Harga", "Harga per unit sebelum PPN.", True, "money", 13),
     _c("Diskon", "Diskon baris dalam rupiah.", kind="money", width=11),
     _c("PPN", "PPN tagihan (sekali per tagihan, di baris pertamanya).", kind="money", width=12),
     _c("Catatan", "Catatan tagihan.", width=22)],
    [["FB-2026-101", "SUP-001", "02/06/2026", "02/07/2026", "M2601-BLK-41", 10, 450000, "", 495000,
      "Restock sepatu"],
     ["FB-2026-101", "SUP-001", "", "", "M2601-BLK-42", 10, 450000, 50000, "", ""],
     ["KD-778", "CV Kardus Makmur", "03/06/2026", "", "Kardus sepatu 40x30x15", 200, 2500, "", "", "Kemasan"]],
    ["Nomor tagihan yang sudah dimiliki supplier itu ditolak.",
     "Barang langsung masuk stok bila \"Terima barang\" dicentang di halaman impor."])

RECEIPTS = Template("receipts", "Penerimaan pembayaran", "Penerimaan", "template-penerimaan", "sales.edit",
    "Satu baris per invoice yang dibayar. Baris tanpa pelanggan melanjutkan penerimaan di atasnya (satu transfer "
    "untuk beberapa invoice).",
    [_c("Tanggal", "Tanggal uang diterima, 31/12/2026.", True, "date", 12),
     _c("Pelanggan", "Nama atau nomor pelanggan. Kosong: lanjutan penerimaan di atasnya.", width=22),
     _c("No. penerimaan", "Nomor bukti penerimaan Anda (opsional).", kind="text"),
     _c("No. invoice", "Nomor invoice atau Referensinya.", True, "text", 18),
     _c("Jumlah", "Jumlah yang melunasi invoice ini.", True, "money", 13),
     _c("Metode", "Tunai, Transfer Bank, QRIS…", width=14),
     _c("Rekening", "Nama rekening penerima. Kosong: rekening yang dipilih di halaman.", width=18),
     _c("Catatan", "Catatan.", width=20),
     _c("Diskon", "Diskon pelunasan untuk invoice ini (menjadi nota kredit).", kind="money", width=11)],
    [["01/06/2026", "C-0001", "", "INV/2026/0001", 5000000, "Transfer Bank", "", "Pelunasan Mei", ""],
     ["02/06/2026", "C-0002", "RC-77", "INV/2026/0002", 18500000, "Tunai", "", "", ""],
     ["", "", "", "INV/2026/0003", 300000, "", "", "", ""]])

_SHOE = {"name": "Sepatu M2601", "sku_induk": "M2601", "category": "Sepatu", "description": "Sepatu kets pria",
    "weight_grams": 900, "length_cm": 32, "width_cm": 20, "height_cm": 12, "brand": "Patuh",
    "material": "Kulit sintetis", "condition": "Baru", "model_number": "M2601", "country_of_origin": "Indonesia",
    "warranty_type": "Garansi toko", "warranty_months": 6, "showcase": "Sepatu Pria",
    "shopee_category": "Sepatu Pria > Sneakers", "tokopedia_category": "Sepatu Pria > Sneakers",
    "Atribut: Gaya": "Kasual", "price": 1198000, "cost_price": 450000, "harga_mitra": 850000}
_PRODUCT_NOTES = {
    "name": ("Nama produk.", True, "", 26), "sku_induk": (("Kode model untuk produk berukuran (tanpa stok). Kosong: "
        "produk tanpa ukuran."), False, "text", 12),
    "sku": ("SKU barang yang dijual dan dihitung stoknya; sama dengan SKU di marketplace.", True, "text", 16),
    "color": ("Warna / varian (produk berukuran).", False, "", 10), "size": ("Ukuran.", False, "text", 8),
    "price": ("Harga jual.", True, "money", 12), "cost_price": ("Harga pokok per unit.", False, "money", 12),
    "harga_mitra": (("Harga jual ke mitra / reseller (Harga mitra). Kosong: harga jual. Harga khusus satu mitra "
        "diisi di halaman mitra."), False, "money", 12),
    "stock": ("Stok awal (tidak untuk baris SKU induk).", False, "number", 8),
    "barcode": ("Barcode / EAN.", False, "text", 15), "category": (("Kategori, sub dengan \">\", mis. Sepatu > "
        "Sneakers."), False, "", 16),
}
_PRODUCT_HEAD = ["name", "sku_induk", "sku", "color", "size", "price", "cost_price", "harga_mitra", "stock", "barcode", "category",
    "description", "weight_grams", "length_cm", "width_cm", "height_cm", "brand", "material", "image_url",
    "condition", "model_number", "min_order", "max_order", "country_of_origin", "warranty_type", "warranty_months",
    "shelf_life_days", "bpom_number", "halal_number", "sni_number", "dangerous_goods", "insurance_required",
    "showcase", "video_url", "size_chart_url", "shopee_category", "tokopedia_category", "Atribut: Gaya"]
_PRODUCT_ROWS = [
    *({**_SHOE, "sku": f"M2601-{code}-{size}", "color": color, "size": size, "stock": stock, "barcode": barcode}
      for color, code, size, stock, barcode in (("Hitam", "BLK", "41", 10, "8991234567890"),
          ("Hitam", "BLK", "42", 8, "8991234567891"), ("Putih", "WHT", "41", 5, "8991234567892"))),
    {"name": "Celana Hitam L", "sku": "CLN-002", "price": 149000, "cost_price": 90000, "stock": 25,
     "category": "Pakaian", "weight_grams": 600, "length_cm": 30, "width_cm": 25, "height_cm": 4, "material": "Katun",
     "condition": "Baru", "min_order": 1, "country_of_origin": "Indonesia", "showcase": "Celana",
     "shopee_category": "Pakaian Pria > Celana"},
]
PRODUCTS = Template("products", "Produk", "Produk", "template-produk", "catalog.edit",
    "Satu baris per SKU. Produk berukuran: satu baris per warna × ukuran dengan sku_induk yang sama; produk tanpa "
    "ukuran: satu baris tanpa sku_induk. Sel kosong tidak mengubah data yang tersimpan.",
    [_c(name, *(_PRODUCT_NOTES.get(name) or ("Opsional; lihat Detail marketplace di halaman produk.",
        False, "", 14))) for name in _PRODUCT_HEAD],
    [[row.get(name, "") for name in _PRODUCT_HEAD] for row in _PRODUCT_ROWS],
    ["Periksa dulu di halaman impor: setiap baris ditandai baru / perbarui / perbaiki sebelum disimpan.",
     "Kolom lain \"Atribut: <nama>\" menjadi atribut produk."])

TRIAL_BALANCE = Template("trial_balance", "Neraca saldo awal", "Neraca saldo", "template-neraca-saldo", "books.edit",
    "Saldo setiap akun pembukuan lama pada tanggal mulai. Isi akun detail saja (bukan akun induk atau baris total); "
    "jumlah Debit harus sama dengan jumlah Kredit.",
    [_c("No. Akun", "Nomor akun di pembukuan lama, mis. 1-1100. Digit pertama menentukan jenisnya (1 aset, 2 utang, "
        "3 modal, 4 pendapatan, 5-6 beban).", True, "text", 12),
     _c("Nama Akun", "Nama akun, mis. Kas Besar, Bank BCA, Piutang Usaha.", True, width=30),
     _c("Tipe Akun", "Kas & Bank, Piutang, Persediaan, Aset Tetap, Utang, Modal… (membantu pencocokan).", width=16),
     _c("Debit", "Saldo debit (aset, beban).", True, "money", 15),
     _c("Kredit", "Saldo kredit (utang, modal, pendapatan, akumulasi penyusutan).", True, "money", 15)],
    [["1-1100", "Kas Besar", "Kas & Bank", 5000000, ""],
     ["1-1200", "Bank BCA", "Kas & Bank", 45000000, ""],
     ["1-1300", "Piutang Usaha", "Piutang", 8000000, ""],
     ["1-1400", "Persediaan Barang", "Persediaan", 60000000, ""],
     ["2-1100", "Utang Usaha", "Utang", "", 12000000],
     ["3-1000", "Modal Disetor", "Modal", "", 100000000],
     ["3-2000", "Laba Ditahan", "Modal", "", 6000000]],
    ["Setiap akun diberi tujuan di halaman (disarankan otomatis, bisa diubah) sebelum diposting.",
     ("Piutang, utang, dan persediaan dirinci lewat dokumennya (invoice, tagihan, stok per barang), bukan angka "
     "totalnya.")])

OPENING_STOCK = Template("opening_stock", "Stok awal per gudang", "Stok", "template-stok-awal", "books.edit",
    "Satu baris per SKU per gudang pada tanggal mulai.",
    [_c("SKU", "SKU produk atau SKU ukuran (bukan SKU induk produk berukuran).", True, "text", 18),
     _c("Gudang", "Nama atau kode gudang. Kosong: gudang utama; nama baru dibuatkan gudang.", width=18),
     _c("Jumlah", "Jumlah unit di gudang itu.", True, "number", 10),
     _c("Harga pokok", "Harga pokok per unit. Kosong: tetap harga pokok produk.", kind="money", width=14)],
    [["M2601-BLK-41", "Gudang Utama", 10, 450000], ["M2601-BLK-41", "Toko Bandung", 4, 450000],
     ["CLN-002", "", 25, 90000]],
    ["Bisa diunggah sebagai file, atau baris-barisnya disalin dan ditempel di halaman."])

OPENING_AR = Template("opening_ar", "Saldo awal piutang", "Piutang", "template-saldo-awal-piutang", "books.edit",
    "Satu baris per invoice lama yang belum lunas pada tanggal mulai: hanya sisanya.",
    [_c("Pelanggan", "Nama pelanggan; pelanggan baru ditambahkan.", True, width=24),
     _c("No. invoice", "Nomor invoice lama.", True, "text", 16),
     _c("Tanggal", "Tanggal invoice, 31/12/2026 (tidak setelah tanggal saldo awal).", True, "date", 12),
     _c("Jatuh tempo", "31/12/2026.", kind="date", width=12),
     _c("Sisa tagihan", "Yang belum dibayar.", True, "money", 14)],
    [["Toko Maju Jaya", "INV-0921", "15/10/2026", "14/11/2026", 3500000],
     ["Budi Santoso", "INV-0934", "28/10/2026", "", 750000]],
    [("Isi sheet Piutang, blok semua barisnya (boleh dengan judul kolom), salin, lalu tempel di halaman Saldo awal › "
     "Piutang per invoice.")], paste=True)

OPENING_AP = Template("opening_ap", "Saldo awal utang", "Utang", "template-saldo-awal-utang", "books.edit",
    "Satu baris per tagihan supplier lama yang belum lunas pada tanggal mulai: hanya sisanya.",
    [_c("Supplier", "Nama supplier; supplier baru ditambahkan.", True, width=24),
     _c("No. tagihan", "Nomor tagihan dari supplier.", True, "text", 16),
     _c("Tanggal", "Tanggal tagihan, 31/12/2026 (tidak setelah tanggal saldo awal).", True, "date", 12),
     _c("Jatuh tempo", "31/12/2026.", kind="date", width=12),
     _c("Sisa tagihan", "Yang belum dibayar.", True, "money", 14)],
    [["PT Sumber Kulit Jaya", "FB-2026-088", "20/10/2026", "19/11/2026", 9000000]],
    [("Isi sheet Utang, blok semua barisnya (boleh dengan judul kolom), salin, lalu tempel di halaman Saldo awal › "
     "Utang per tagihan.")], paste=True)

CASH_BOOK = Template("cash_book", "Buku kas", "Buku kas", "template-buku-kas", "books.edit",
    "Satu baris per uang masuk atau keluar. Setiap kategori dipetakan sekali ke akun di halaman impor.",
    [_c("Tanggal", "31/12/2026.", True, "date", 12),
     _c("Keterangan", "Untuk apa uang itu.", True, width=30),
     _c("Masuk", "Uang masuk (isi Masuk atau Keluar).", kind="money", width=13),
     _c("Keluar", "Uang keluar.", kind="money", width=13),
     _c("Kategori", "Mis. Sewa, Gaji, Listrik, Penjualan tunai, Tarik tunai.", True, width=18),
     _c("Rekening", "Kas atau rekening bank. Kosong: rekening yang dipilih di halaman.", width=16),
     _c("Kontak", "Pelanggan atau supplier (opsional).", width=18)],
    [["01/12/2026", "Sewa ruko Desember", "", 4500000, "Sewa", "BCA", "Pak Rudi"],
     ["02/12/2026", "Penjualan tunai toko", 1250000, "", "Penjualan tunai", "Kas", ""],
     ["03/12/2026", "Setor kas ke BCA", "", 1000000, "Setor ke bank", "Kas", ""]],
    ["Baris yang sudah pernah diimpor dilewati, jadi file yang sama boleh diunggah ulang."])

# Read by channels/parsers/income.py and channels/wallet.py through the upload box on Impor & rekonsiliasi, which finds
# the columns by the words in these titles: tests/test_marketplace_templates.py keeps the two in step.
MARKETPLACE_INCOME = Template("marketplace_income", "Penghasilan marketplace", "Penghasilan", "template-penghasilan-marketplace",
    "channels.income", "Satu baris per pesanan yang uangnya sudah cair. Pakai ini hanya bila laporan penghasilan dari Seller "
    "Center tidak bisa diunduh. Pesanannya harus sudah masuk lebih dulu.",
    [_c("No. Pesanan", "Nomor pesanan persis seperti di Seller Center.", True, "text", 24),
     _c("Tanggal dana dilepaskan", "Hari uangnya cair, 31/12/2026.", True, "date", 16),
     _c("Total penghasilan", "Uang yang benar-benar cair untuk pesanan ini, setelah semua potongan.", True, "money", 16),
     _c("Komisi", "Biaya administrasi atau komisi marketplace.", kind="money", width=14),
     _c("Biaya layanan", "Program gratis ongkir, cashback dan layanan lain.", kind="money", width=14),
     _c("Biaya transaksi", "Biaya proses pesanan atau pembayaran.", kind="money", width=14),
     _c("Voucher penjual", "Voucher yang Anda tanggung.", kind="money", width=14),
     _c("Selisih ongkir", "Ongkir yang dipotong dari Anda.", kind="money", width=14),
     _c("Komisi afiliasi", "Komisi untuk afiliasi.", kind="money", width=14),
     _c("Biaya iklan", "Iklan yang dipotong dari pesanan ini.", kind="money", width=14),
     _c("PPh 22", "Pajak yang dipungut marketplace.", kind="money", width=14)],
    [["2610CONTOH1", "15/12/2026", 178500, 12000, 6000, 1250, "", 1250, "", "", 1000],
     ["2610CONTOH2", "16/12/2026", 69000, 4500, 1500, "", "", "", "", "", ""]],
    ["Tulis potongan sebagai angka biasa, tanpa tanda minus. Potongan yang tidak dirinci tetap terhitung sebagai biaya lain.",
     "Pesanan yang sudah tercatat cair tidak dicatat dua kali."])

MARKETPLACE_WALLET = Template("marketplace_wallet", "Riwayat saldo penjual", "Saldo", "template-riwayat-saldo", "channels.income",
    "Satu baris per uang masuk atau keluar dari saldo penjual di marketplace, satu file untuk satu toko.",
    [_c("Tanggal", "Hari transaksinya, 31/12/2026.", True, "date", 14),
     _c("Jenis transaksi", "Penarikan dana, Isi saldo iklan, Denda, Kompensasi, atau Penghasilan pesanan.", True, width=24),
     _c("Keterangan", "Mis. ke rekening bank mana.", width=30),
     _c("No. Pesanan", "Hanya untuk penghasilan pesanan.", kind="text", width=22),
     _c("Uang masuk", "Isi Uang masuk atau Uang keluar, jangan keduanya.", kind="money", width=16),
     _c("Uang keluar", "Penarikan, iklan, dan denda.", kind="money", width=16)],
    [["15/12/2026", "Penarikan dana", "Ke BCA", "", "", 500000],
     ["16/12/2026", "Isi saldo iklan", "Iklan toko", "", "", 100000],
     ["17/12/2026", "Kompensasi", "Paket hilang", "", 75000, ""]],
    ["Penghasilan yang sudah dicatat dari laporan penghasilan tidak dicatat dua kali."])

TEMPLATES = {t.key: t for t in (MARKETPLACE_INCOME, MARKETPLACE_WALLET, SUPPLIERS, CUSTOMERS, BILLS, RECEIPTS, PRODUCTS, TRIAL_BALANCE, OPENING_STOCK,
                                OPENING_AR, OPENING_AP, CASH_BOOK)}


def workbook(template):
    """The template as an openpyxl Workbook."""
    from openpyxl import Workbook
    from openpyxl.comments import Comment
    from openpyxl.styles import Alignment, Font, PatternFill

    name = settings.PLATFORM_NAME
    book = Workbook()
    book.properties.creator = name
    book.properties.title = f"Template {template.title} · {name}"
    book.properties.version = VERSION
    required_fill, optional_fill = PatternFill("solid", fgColor=PRIMARY), PatternFill("solid", fgColor=ICE)

    def head(sheet, titles, columns):
        sheet.append(titles)
        for cell, column in zip(sheet[1], columns, strict=True):
            cell.font = Font(bold=True, color="FFFFFF" if column.required else INK)
            cell.fill = required_fill if column.required else optional_fill
            cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
            sheet.column_dimensions[cell.column_letter].width = column.width
        sheet.row_dimensions[1].height = 30
        sheet.freeze_panes = "A2"

    data = book.active
    data.title = template.sheet[:31]
    head(data, [c.title for c in template.columns], template.columns)
    for cell, column in zip(data[1], template.columns, strict=True):
        cell.comment = Comment(("Wajib. " if column.required else "Opsional. ") + column.note, name,
            width=300, height=120)
        style = {"text": "@", "date": "@", "money": "#,##0", "number": "0"}.get(column.kind)
        if style:
            for row in range(2, DATA_ROWS + 2):
                data.cell(row, cell.column).number_format = style
    data.sheet_properties.tabColor = PRIMARY

    sample = book.create_sheet("Contoh")
    head(sample, [c.title for c in template.columns], template.columns)
    for values in template.examples:
        sample.append(values)
    for row in sample.iter_rows(min_row=2):
        for cell, column in zip(row, template.columns, strict=False):
            if column.kind == "money":
                cell.number_format = "#,##0"
    sample.sheet_properties.tabColor = ICE

    guide = book.create_sheet("Petunjuk")
    guide.column_dimensions["A"].width = 22
    guide.column_dimensions["B"].width = 10
    guide.column_dimensions["C"].width = 90
    guide.append([f"{name} · Template {template.title}"])
    guide["A1"].font = Font(bold=True, size=14, color=PRIMARY)
    guide.append([f"Versi {VERSION}. Template resmi {name}; judul kolom jangan diubah atau dihapus."])
    guide["A2"].font = Font(italic=True, color="5B7186")
    guide.append([])
    how = (f"Isi sheet \"{template.sheet}\" mulai baris 2, lalu salin barisnya dan tempel di halaman impor."
           if template.paste else f"Isi sheet \"{template.sheet}\" mulai baris 2, lalu unggah file ini di halaman "
           "impor. Sheet Contoh dan Petunjuk tidak dibaca.")
    for line in (template.intro, how, *template.rules):
        guide.append([line])
        guide.merge_cells(start_row=guide.max_row, start_column=1, end_row=guide.max_row, end_column=3)
        guide.cell(guide.max_row, 1).alignment = Alignment(wrap_text=True, vertical="top")
        guide.row_dimensions[guide.max_row].height = 32
    guide.append([])
    guide.append(["Kolom", "Wajib", "Keterangan"])
    for cell in guide[guide.max_row]:
        cell.font, cell.fill = Font(bold=True, color="FFFFFF"), required_fill
    for column in template.columns:
        guide.append([column.title, "Ya" if column.required else "", column.note])
        guide.cell(guide.max_row, 3).alignment = Alignment(wrap_text=True, vertical="top")
        guide.cell(guide.max_row, 1).fill = PatternFill("solid", fgColor=FROST)
        if column.required:
            guide.cell(guide.max_row, 1).font = Font(bold=True, color=INK)
    guide.sheet_properties.tabColor = INK
    return book


def download(template, *, as_csv=False):
    """The template as a download: Excel, or the plain CSV (titles + examples) with ``as_csv``."""
    if as_csv:
        response = HttpResponse(content_type="text/csv; charset=utf-8")
        response["Content-Disposition"] = f'attachment; filename="{template.filename}.csv"'
        response.write("﻿")
        writer = csv.writer(response)
        writer.writerow([c.title for c in template.columns])
        writer.writerows(template.examples)
        return response
    out = io.BytesIO()
    workbook(template).save(out)
    response = HttpResponse(out.getvalue(),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    response["Content-Disposition"] = f'attachment; filename="{template.filename}.xlsx"'
    return response
