"""Impor data: every import on one page, each with what it accepts, its template and what the last run did.

Nothing is imported here: each card opens the page that already checks a file and shows a preview before saving.
A card is shown only when the person may use that import and the company's plan includes its page."""
from django.conf import settings
from django.urls import NoReverseMatch, reverse

from apps.shops.models import AuditLog
from apps.shops.permissions import can


def _url(name, *args):
    try:
        return reverse(name, args=args)
    except NoReverseMatch:
        return ""


def _template_url(template):
    """``"@key"`` is our template at ``merchant-import-template``; anything else is a URL name."""
    if template.startswith("@"):
        return _url("merchant-import-template", template[1:])
    return _url(template) if template else ""


CARDS = [
    # key, title, what it does, accepts ({platform} = the system's name), page, template ("@key" = an entry of
    # shops.import_templates.TEMPLATES, else a URL name), permission, group
    ("sales", "Penjualan dari Excel", ("Template penjualan standar (SKU, saluran dan status dipilih dari daftar) "
     "menjadi invoice: stok keluar, HPP, jurnal, mitra, retur. File yang belum sesuai ditolak per baris."),
     "Template Excel {platform} · Penjualan", "merchant-invoice-batch", "merchant-invoice-batch-template", "sales.edit", "Penjualan"),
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
     "Referensi)."), "Template Excel {platform} · Penerimaan", "merchant-receipt-import",
     "merchant-receipt-import-template", "sales.edit", "Penjualan"),
    ("products", "Produk", ("Produk, SKU, harga, harga pokok, dan stok. Kunci SKU atau nama produk; periksa dulu sebelum "
     "simpan."), "Template Excel {platform} · Produk", "merchant-product-import",
     "merchant-product-import-template", "catalog.edit", "Stok"),
    ("marketplace_products", "Produk dari Shopee / TikTok Shop", ("File produk Seller Center menjadi produk "
     "dengan varian dan ukuran; SKU marketplace dipakai apa adanya agar file pesanan langsung cocok."),
     "Ubah massal Shopee · edit massal TikTok Shop (.xlsx / .csv)", "merchant-product-import-marketplace", "",
     "catalog.edit", "Stok"),
    ("customers", "Pelanggan", "Nama, kode pelanggan, kontak, alamat, NPWP, termin.", "Template Excel {platform} · Pelanggan", "merchant-customer-import",
     "merchant-customer-import-template", "customers.edit", "Pelanggan"),
    ("suppliers", "Supplier", "Nama, kode supplier, kontak, alamat, NPWP, termin pembayaran.",
     "Template Excel {platform} · Supplier", "merchant-supplier-import", "merchant-supplier-import-template",
     "books.edit", "Pembelian"),
    ("bills", "Tagihan pembelian", ("Tagihan supplier: barang langsung masuk stok dengan harga pokok rata-rata, biaya ke "
     "akun yang dipilih, PPN masukan."), "Template Excel {platform} · Tagihan", "merchant-bill-import",
     "merchant-bill-import-template", "books.edit", "Pembelian"),
    ("cash_book", "Buku kas", ("Catatan uang masuk dan keluar dari aplikasi pencatatan sederhana atau Excel menjadi "
     "Terima uang / Kirim uang; setiap kategori dipetakan sekali ke akun."), "Template Excel {platform} · Buku kas · tempel",
     "merchant-cash-import", "@cash_book", "books.edit", "Kas & bank"),
    ("trial_balance", "Neraca saldo awal", ("Pindah dari pembukuan lama per tanggal mulai: saldo setiap akun "
     "menjadi saldo awal, dengan urutan migrasi dan pencocokan per akun."), "Template Excel {platform} · Neraca saldo",
     "merchant-opening-trial-balance", "@trial_balance", "books.edit", "Saldo awal"),
    ("opening_stock", "Stok awal per gudang", ("Jumlah barang per gudang dan per ukuran pada tanggal mulai, dengan "
     "harga pokok; gudang baru dibuat."), "Template Excel {platform} · Stok · tempel",
     "merchant-opening-stock", "@opening_stock", "books.edit", "Saldo awal"),
    ("opening_ar", "Saldo awal piutang", ("Invoice lama yang belum dibayar saat mulai memakai Patuhdata: hanya "
     "piutangnya, tanpa penjualan, stok, atau PPN."), "Template Excel {platform} · Piutang (salin & tempel)",
     "merchant-opening-invoices", "@opening_ar",
     "books.edit", "Saldo awal"),
    ("opening_ap", "Saldo awal utang", "Tagihan supplier lama yang belum dibayar: hanya utangnya.",
     "Template Excel {platform} · Utang (salin & tempel)",
     "merchant-opening-bills", "@opening_ap", "books.edit", "Saldo awal"),
]
# One line icon per import (24 × 24, stroke only, drawn for Patuhdata), shown in the card's corner.
ICONS = {
    "sales": '<path d="M6 3h12v18l-3-2-3 2-3-2-3 2z"/><path d="M9 8h6M9 12h6M9 16h3"/>',
    "marketplace": '<path d="M5 8h14l-1.2 12H6.2z"/><path d="M9 8V6.5a3 3 0 0 1 6 0V8"/><path d="M9.5 13.5l2 2 3.5-4"/>',
    "income": '<rect x="3" y="6" width="18" height="12" rx="2"/><circle cx="12" cy="12" r="2.5"/><path d="M6.5 9.5h.01M17.5 14.5h.01"/>',
    "wallet": '<path d="M4 7h14a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2H4z"/><path d="M4 7V6a2 2 0 0 1 2-2h10"/><path d="M15.5 13.5h4.5"/>',
    "receipts": '<circle cx="12" cy="12" r="9"/><path d="M8 12.2l2.8 2.8L16 9.5"/>',
    "products": '<path d="M3 7.5l9-4.5 9 4.5-9 4.5z"/><path d="M3 7.5v9l9 4.5 9-4.5v-9"/><path d="M12 12v9"/>',
    "marketplace_products": '<path d="M3 12.5V4h8.5L21 13.5 13.5 21z"/><circle cx="7.5" cy="8" r="1.5"/>',
    "customers": '<circle cx="9" cy="8" r="3.5"/><path d="M2.5 20c.8-3.5 3.4-5.5 6.5-5.5s5.7 2 6.5 5.5"/><path d="M16 4.6a3.5 3.5 0 0 1 0 6.8M18.5 14.8c1.6.9 2.6 2.6 3 5.2"/>',
    "suppliers": '<path d="M2 6h12v10H2z"/><path d="M14 9h4l4 4v3h-8"/><circle cx="6" cy="18" r="2"/><circle cx="18" cy="18" r="2"/>',
    "bills": '<path d="M6 2.5h8.5L19 7v14.5H6z"/><path d="M14 2.5V7h5"/><path d="M9 12h7M9 16h7"/>',
    "cash_book": '<path d="M5 4.5A1.5 1.5 0 0 1 6.5 3H19v15H6.5A1.5 1.5 0 0 0 5 19.5z"/><path d="M5 19.5A1.5 1.5 0 0 0 6.5 21H19v-3"/><path d="M9 7.5h6M9 11h4"/>',
    "trial_balance": '<path d="M12 3.5v17M7 20.5h10M4.5 7h15"/><path d="M4.5 7 2 13a2.6 2.6 0 0 0 5 0z"/><path d="M19.5 7 17 13a2.6 2.6 0 0 0 5 0z"/>',
    "opening_stock": '<path d="M3 10l9-6 9 6v11H3z"/><path d="M7 21v-7h10v7M7 17.5h10"/>',
    "opening_ar": '<path d="M3 5h11v14H3z"/><path d="M21 12h-8.5M15.5 9l-3 3 3 3"/>',
    "opening_ap": '<path d="M10 5h11v14H10z"/><path d="M2.5 12H11M8 9l3 3-3 3"/>',
}
# Where each import's file comes from: shown as badges. A logo is used when the official file was put in
# static/img/marketplaces/<slug>.svg (or .png); otherwise the badge is the name in text.
SOURCES = {
    "sales": ["Template", "Excel"], "marketplace": ["Shopee", "TikTok Shop", "Tokopedia", "Lazada"],
    "income": ["Shopee", "TikTok Shop", "Tokopedia", "Lazada"], "wallet": ["Shopee", "TikTok Shop"],
    "receipts": ["Template", "Excel"], "products": ["Template", "Excel", "CSV"],
    "marketplace_products": ["Shopee", "TikTok Shop"], "customers": ["Template", "Excel"],
    "suppliers": ["Template", "Excel"], "bills": ["Template", "Excel"], "cash_book": ["Template", "Excel", "CSV"],
    "trial_balance": ["Template", "Excel"], "opening_stock": ["Template", "Excel"], "opening_ar": ["Template", "Excel"],
    "opening_ap": ["Template", "Excel"],
}
LOGO_DIR = "img/marketplaces"


def _slug(name):
    return name.lower().replace(" ", "-")


def source_badges(key):
    """``[{"name", "logo"}]`` for a card: ``logo`` is the static path of the official logo when one was added."""
    from django.contrib.staticfiles import finders
    out = []
    for name in SOURCES.get(key, []):
        if name == "Template":                 # our own template: shown under the system's name
            name = f"Template {settings.PLATFORM_NAME}"
        logo = ""
        for ext in ("svg", "png", "webp"):
            path = f"{LOGO_DIR}/{_slug(name)}.{ext}"
            if finders.find(path):
                logo = path
                break
        out.append({"name": name, "logo": logo, "short": name[:1]})
    return out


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
        out.append({"key": key, "title": title, "what": what, "url": url,
            "template": _template_url(template), "accepts": accepts.format(platform=settings.PLATFORM_NAME), "group": group, "last": _last(store, key),
            "icon": ICONS.get(key, ""), "sources": source_badges(key)})
    return out
