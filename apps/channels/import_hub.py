"""Impor data: every import on one page, each with its template and what the last run did.

Nothing is imported here: each row opens the page that already checks a file and shows a preview before saving.
A row is shown only when the person may use that import and the company's plan includes its page."""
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
    # key, title, what it does, page, template ("@key" = an entry of
    # shops.import_templates.TEMPLATES, else a URL name), permission, group
    ("sales", "Penjualan dari Excel", "Setiap baris menjadi invoice lengkap dengan stok keluar, HPP, dan jurnalnya.",
     "merchant-invoice-batch", "merchant-invoice-batch-template", "sales.edit", "Penjualan"),
    ("marketplace", "Pesanan marketplace", "Laporan pesanan dari Seller Center. Pesanan selesai menjadi penjualan.",
     "merchant-import", "merchant-order-template", "channels.manage",
     "Marketplace"),
    ("income", "Penghasilan marketplace", "Laporan penghasilan: dana cair, potongan per jenis, dan PPh 22.",
     "merchant-income-import", "@marketplace_income", "channels.income",
     "Marketplace"),
    ("wallet", "Riwayat saldo penjual", "Dana cair, penarikan ke bank, dan iklan yang dibayar dari Saldo Penjual.",
     "merchant-marketplace-recon", "@marketplace_wallet", "channels.income", "Marketplace"),
    ("receipts", "Penerimaan pembayaran", "Pembayaran pelanggan melunasi invoice menurut nomor invoice atau referensinya.",
     "merchant-receipt-import",
     "merchant-receipt-import-template", "sales.edit", "Penjualan"),
    ("products", "Produk", "Nama, SKU, harga, harga pokok, dan stok.",
     "merchant-product-import",
     "merchant-product-import-template", "catalog.edit", "Stok"),
    ("marketplace_products", "Produk dari Shopee / TikTok Shop", "File produk Seller Center, lengkap dengan varian, ukuran, dan SKU aslinya.",
     "merchant-product-import-marketplace", "",
     "catalog.edit", "Stok"),
    ("customers", "Pelanggan", "Nama, kode, kontak, alamat, NPWP, dan termin.",
     "merchant-customer-import",
     "merchant-customer-import-template", "customers.edit", "Pelanggan"),
    ("suppliers", "Supplier", "Nama, kode, kontak, alamat, NPWP, dan termin pembayaran.",
     "merchant-supplier-import", "merchant-supplier-import-template",
     "books.edit", "Pembelian"),
    ("bills", "Tagihan pembelian", "Tagihan supplier. Barangnya masuk stok, biayanya masuk ke akun yang dipilih.",
     "merchant-bill-import",
     "merchant-bill-import-template", "books.edit", "Pembelian"),
    ("cash_book", "Buku kas", "Uang masuk dan keluar dari Excel atau aplikasi pencatatan.",
     "merchant-cash-import", "@cash_book", "books.edit", "Kas & bank"),
    ("trial_balance", "Neraca saldo awal", "Saldo setiap akun dari pembukuan lama pada tanggal mulai.",
     "merchant-opening-trial-balance", "@trial_balance", "books.edit", "Saldo awal"),
    ("opening_stock", "Stok awal per gudang", "Jumlah dan harga pokok barang per gudang dan ukuran pada tanggal mulai.",
     "merchant-opening-stock", "@opening_stock", "books.edit", "Saldo awal"),
    ("opening_ar", "Saldo awal piutang", "Invoice lama yang belum dibayar, hanya piutangnya.",
     "merchant-opening-invoices", "@opening_ar",
     "books.edit", "Saldo awal"),
    ("opening_ap", "Saldo awal utang", "Tagihan supplier lama yang belum dibayar, hanya utangnya.",
     "merchant-opening-bills", "@opening_ap", "books.edit", "Saldo awal"),
]
# The marketplaces an import reads files from: shown under its name. A logo is used when the official file was put in
# static/img/marketplaces/<slug>.svg (or .png); otherwise the name is text.
SOURCES = {
    "marketplace": ["Shopee", "TikTok Shop", "Tokopedia"],
    "income": ["Shopee", "TikTok Shop", "Tokopedia"], "wallet": ["Shopee", "TikTok Shop"],
    "marketplace_products": ["Shopee", "TikTok Shop"],
}
LOGO_DIR = "img/marketplaces"
# The one list of marketplaces a person picks from (``_marketplace_picker.html``, on Impor & rekonsiliasi and Impor
# pesanan). ``soon`` ones are shown grey and cannot be pressed. ``paths``: where Seller Center keeps each report
# (``REPORTS``); a report without a path is one we have not seen there, so the page offers the template instead.
MARKETS = [
    {"code": "shopee", "name": "Shopee", "logo": f"{LOGO_DIR}/shopee-full.png", "note": "", "file": "shopee",
     "platforms": ("shopee",), "paths": {"orders": ("Pesanan Saya", "Ekspor"),
        "income": ("Keuangan", "Penghasilan Saya", "Unduh"), "wallet": ("Keuangan", "Saldo Penjual", "Unduh")}},
    {"code": "tokopedia", "name": "TikTok Shop", "logo": f"{LOGO_DIR}/tiktok-shop.png", "note": "dan Tokopedia",
     "file": "tiktok-tokopedia", "platforms": ("tokopedia", "tiktok_shop"), "paths": {
        "orders": ("Pesanan", "Kelola pesanan", "Ekspor"), "income": ("Keuangan", "Penghasilan / Settlement", "Ekspor")}},
    {"code": "lazada", "name": "Lazada", "soon": True},
    {"code": "blibli", "name": "Blibli", "soon": True},
]
REPORTS = [     # key, title, what is in it, how often, icon, permission of its template
    ("orders", "Laporan pesanan", "Apa saja yang terjual.", "Seminggu sekali", "bag", "channels.manage"),
    ("income", "Laporan penghasilan", "Uang yang cair dan potongannya.", "Seminggu atau sebulan sekali", "cash", "channels.income"),
    ("wallet", "Riwayat saldo", "Penarikan ke bank dan iklan.", "Sebulan sekali", "wallet", "channels.income"),
]


def market(code):
    return next((m for m in MARKETS if m["code"] == code and not m.get("soon")), None)


def file_name(name, chosen):
    """``template-x.xlsx`` as ``template-x-shopee.xlsx`` for the marketplace it was downloaded for."""
    if not chosen:
        return name
    stem, dot, extension = name.partition(".")
    return f"{stem}-{chosen['file']}{dot}{extension}"


def markets(store, user, shops, start, end):
    """``MARKETS`` for the guide on Impor & rekonsiliasi: each report with its template and whether it is in for the
    month. ``shops``: ``marketplace_month.build``'s, whose counts are used. ``picked`` is the one opened first."""
    from apps.accounting.models import CashTransaction

    from .wallet import wallet_of
    out = []
    for entry in MARKETS:
        if entry.get("soon"):
            out.append(entry)
            continue
        mine = [shop for shop in shops if shop["channel"].platform in entry["platforms"]]
        wallets = [account for account in (wallet_of(shop["channel"]) for shop in mine) if account]
        counts = {"orders": sum(shop["counts"]["orders"] for shop in mine),
            "income": sum(shop["row"]["released_count"] for shop in mine),
            "wallet": CashTransaction.objects.filter(store=store, bank_account__in=wallets, voided=False,
                reference__startswith="mw-", date__range=(start, end)).count() if wallets else 0}
        words = {"orders": "pesanan masuk", "income": "pesanan sudah cair", "wallet": "transaksi saldo tercatat"}
        links = {"orders": _url("merchant-order-template"), "income": _url("merchant-import-template", "marketplace_income"),
            "wallet": _url("merchant-import-template", "marketplace_wallet")}
        reports = [{"key": key, "title": title, "what": what, "often": often, "icon": icon, "path": entry["paths"].get(key),
            "done": f"{counts[key]} {words[key]}" if counts[key] else "",
            "template": f"{links[key]}?untuk={entry['code']}" if can(user, store, permission) else ""}
            for key, title, what, often, icon, permission in REPORTS]
        out.append({**entry, "reports": reports, "mine": bool(mine), "done": sum(bool(r["done"]) for r in reports)})
    first = next((m for m in out if m.get("mine") and m["done"] < len(REPORTS)), None) or next(
        (m for m in out if m.get("mine")), None)
    if first:
        first["picked"] = True
    return out


def _slug(name):
    return name.lower().replace(" ", "-")


def source_badges(key):
    """``[{"name", "logo"}]`` for a card: ``logo`` is the static path of the official logo when one was added."""
    from django.contrib.staticfiles import finders
    out = []
    for name in SOURCES.get(key, []):
        logo = ""
        for ext in ("svg", "png", "webp"):
            path = f"{LOGO_DIR}/{_slug(name)}.{ext}"
            if finders.find(path):
                logo = path
                break
        out.append({"name": name, "logo": logo})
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
    for key, title, what, page, template, permission, group in CARDS:
        url = _url(page)
        if not url or not can(user, store, permission) or (not everything and not path_open(url)):
            continue
        out.append({"key": key, "title": title, "what": what, "url": url,
            "template": _template_url(template), "group": group, "last": _last(store, key),
            "sources": source_badges(key)})
    order = [card["group"] for card in out]           # one block per area, in the order the areas first appear
    return sorted(out, key=lambda card: order.index(card["group"]))
