"""Impor data: every import on one page, each with what it accepts, its template and what the last run did.

Nothing is imported here: each card opens the page that already checks a file and shows a preview before saving.
A card is shown only when the person may use that import and the company's plan includes its page."""
from django.urls import NoReverseMatch, reverse

from apps.shops.models import AuditLog
from apps.shops.permissions import can


def _url(name, *args):
    try:
        return reverse(name, args=args)
    except NoReverseMatch:
        return ""


CARDS = [
    # key, title, what it does, accepts, page, template, permission, group
    ("sales", "Penjualan dari Excel", ("Template penjualan standar (SKU, saluran dan status dipilih dari daftar) "
     "menjadi invoice: stok keluar, HPP, jurnal, mitra, retur. File yang belum sesuai ditolak per baris."),
     "Template penjualan Patuhdata · faktur penjualan Accurate", "merchant-invoice-batch", "merchant-invoice-batch-template", "sales.edit", "Penjualan"),
    ("marketplace", "Pesanan marketplace", ("Laporan pesanan dari Seller Center: pesanan selesai menjadi penjualan, yang "
     "batal ikut tercatat."), "Shopee · TikTok Shop / Tokopedia · Lazada", "merchant-import", "", "channels.manage",
     "Marketplace"),
    ("income", "Penghasilan marketplace", ("Laporan penghasilan / settlement: dana cair ke rekening, biaya per jenis, "
     "PPh 22."), "Shopee · TikTok Shop / Tokopedia · Lazada", "merchant-income-import", "", "channels.income",
     "Marketplace"),
    ("wallet", "Riwayat saldo penjual", ("Saldo Penjual Shopee / TikTok Shop: dana cair pesanan, penarikan ke bank "
     "(transfer), iklan dan biaya dari saldo; saldo akhir dicocokkan."), "Riwayat transaksi saldo (.xlsx / .csv)",
     "merchant-marketplace-recon", "", "channels.income", "Marketplace"),
    ("receipts", "Penerimaan pembayaran", ("Pembayaran pelanggan melunasi invoice (dicocokkan dengan nomor invoice atau "
     "Referensi)."), "Template Patuhdata · penerimaan penjualan Accurate", "merchant-receipt-import",
     "merchant-receipt-import-template", "sales.edit", "Penjualan"),
    ("products", "Produk", ("Produk, SKU, harga, harga pokok, dan stok. Kunci SKU atau nama produk; periksa dulu sebelum "
     "simpan."), "Template Patuhdata · daftar barang Accurate", "merchant-product-import",
     "merchant-product-import-template", "catalog.edit", "Stok"),
    ("marketplace_products", "Produk dari Shopee / TikTok Shop", ("File produk Seller Center menjadi produk "
     "dengan varian dan ukuran; SKU marketplace dipakai apa adanya agar file pesanan langsung cocok."),
     "Ubah massal Shopee · edit massal TikTok Shop (.xlsx / .csv)", "merchant-product-import-marketplace", "",
     "catalog.edit", "Stok"),
    ("customers", "Pelanggan", "Nama, kode pelanggan, kontak, alamat, NPWP, termin.", ("Template Patuhdata · pelanggan "
     "Accurate (isi ID Pelanggan sama dengan Customer No. di faktur)"), "merchant-customer-import",
     "merchant-customer-import-template", "customers.edit", "Pelanggan"),
    ("suppliers", "Supplier", "Nama, kode supplier, kontak, alamat, NPWP, termin pembayaran.",
     "Template Patuhdata · daftar pemasok Accurate", "merchant-supplier-import", "merchant-supplier-import-template",
     "books.edit", "Pembelian"),
    ("bills", "Tagihan pembelian", ("Tagihan supplier: barang langsung masuk stok dengan harga pokok rata-rata, biaya ke "
     "akun yang dipilih, PPN masukan."), "Template Patuhdata · faktur pembelian Accurate", "merchant-bill-import",
     "merchant-bill-import-template", "books.edit", "Pembelian"),
    ("cash_book", "Buku kas", ("Catatan uang masuk dan keluar dari aplikasi pencatatan sederhana atau Excel menjadi "
     "Terima uang / Kirim uang; setiap kategori dipetakan sekali ke akun."), "Excel · CSV · tempel",
     "merchant-cash-import", "", "books.edit", "Kas & bank"),
    ("trial_balance", "Neraca saldo Accurate", ("Pindah dari Accurate per tanggal mulai: saldo setiap akun menjadi "
     "saldo awal, dengan urutan migrasi dan pencocokan per akun."), "Neraca Saldo Accurate (Excel)",
     "merchant-opening-trial-balance", "", "books.edit", "Saldo awal"),
    ("opening_stock", "Stok awal per gudang", ("Jumlah barang per gudang dan per ukuran pada tanggal mulai, dengan "
     "harga pokok; gudang baru dibuat."), "Tempel · Excel · kuantitas barang per gudang Accurate",
     "merchant-opening-stock", "", "books.edit", "Saldo awal"),
    ("opening_ar", "Saldo awal piutang", ("Invoice lama yang belum dibayar saat mulai memakai Patuhdata: hanya "
     "piutangnya, tanpa penjualan, stok, atau PPN."), "Tempel dari Excel", "merchant-opening-invoices", "",
     "books.edit", "Saldo awal"),
    ("opening_ap", "Saldo awal utang", "Tagihan supplier lama yang belum dibayar: hanya utangnya.",
     "Tempel dari Excel", "merchant-opening-bills", "", "books.edit", "Saldo awal"),
]
LAST_ACTION = {"sales": ("invoice.created", {"details__mode": "batch"}), "income": ("channel.income_imported", {}),
    "receipts": ("receipts.imported", {}), "products": ("products.csv_imported", {}),
    "marketplace_products": ("products.marketplace_imported", {}),
    "wallet": ("channel.wallet_imported", {}),
    "customers": ("customers.imported", {}), "suppliers": ("suppliers.imported", {}), "bills": ("bills.imported", {})}


def _last(store, key):
    """``(when, who, text)`` of the last run of this import, or None."""
    if key == "marketplace":
        from .models import ImportBatch
        batch = ImportBatch.objects.filter(store=store).select_related("channel", "imported_by").order_by(
            "-imported_at").first()
        if batch:
            return batch.imported_at, batch.imported_by, f"{batch.channel.name}: {batch.file_name or 'file'}"
        return None
    if key == "cash_book":
        log = AuditLog.objects.filter(store=store, action="cash.imported").select_related("actor").order_by(
            "-created_at").first()
        return (log.created_at, log.actor, f"{(log.details or {}).get('count', '')} transaksi") if log else None
    if key == "opening_stock":
        log = AuditLog.objects.filter(store=store, action="opening.stock_imported").select_related("actor").order_by(
            "-created_at").first()
        return (log.created_at, log.actor, f"{(log.details or {}).get('rows', '')} baris") if log else None
    if key == "trial_balance":
        from apps.accounting.models import TrialBalanceImport
        row = TrialBalanceImport.objects.filter(store=store).select_related("uploaded_by").first()
        if not row:
            return None
        state = "diposting" if row.posted_at else "diunggah, belum diposting"
        return row.uploaded_at, row.uploaded_by, f"per {row.date:%d/%m/%Y}, {state}"
    if key in ("opening_ar", "opening_ap"):
        if key == "opening_ar":
            from apps.tax.models import Invoice
            row = Invoice.objects.filter(store=store, order__order_type="opening").order_by("-created_at").first()
        else:
            from apps.accounting.models import Bill
            row = Bill.objects.filter(store=store, is_opening=True).order_by("-created_at").first()
        return (row.created_at, None, f"terakhir {row.number}") if row else None
    action, extra = LAST_ACTION[key]
    log = AuditLog.objects.filter(store=store, action=action, **extra).select_related("actor").order_by(
        "-created_at").first()
    if log is None:
        return None
    details = log.details or {}
    if key == "sales":
        text = "invoice dibuat dari Excel"
    elif key == "income":
        text = f"{details.get('orders', 0)} pesanan, {details.get('payouts', 0)} pencairan"
    elif key in ("products", "suppliers"):
        text = f"{details.get('created', 0)} baru, {details.get('updated', 0)} diperbarui"
    elif key == "bills":
        text = f"{details.get('count', 0)} tagihan"
    elif key == "customers":
        text = f"{details.get('created', details.get('rows', 0))} pelanggan"
    else:
        text = f"{details.get('count', details.get('receipts', ''))} penerimaan".strip()
    return log.created_at, log.actor, text


def cards(store, user):
    """The import cards this person may use, in the order a company moving in needs them."""
    from apps.billing.modules import full_books, path_open
    everything = full_books(store)
    out = []
    for key, title, what, accepts, page, template, permission, group in CARDS:
        url = _url(page)
        if not url or not can(user, store, permission) or (not everything and not path_open(url)):
            continue
        out.append({"key": key, "title": title, "what": what, "accepts": accepts, "url": url,
            "template": _url(template) if template else "", "group": group, "last": _last(store, key)})
    return out
