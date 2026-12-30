"""The back-office sidebar, defined once.

Three cards: sales with its channels, customers and what they owe; purchasing and stock; cash, reports, tax and the
ledger. Settings stand alone.
Each link knows which paths belong to it; the most specific match is the active page and its
group opens by itself, so the sidebar always shows where you are."""
from dataclasses import dataclass, field

from django import template
from django.urls import NoReverseMatch, reverse

from apps.shops.permissions import roles as permission_roles

register = template.Library()


@dataclass
class Link:
    label: str
    url: str
    args: tuple = ()
    query: str = ""  # e.g. "channel=abshop": active only with this query
    match: tuple = ()  # extra path prefixes; "=/path/" matches that path exactly
    roles: frozenset = frozenset()  # empty: everyone
    when: str = ""  # context flag that must be truthy
    badge: str = ""  # context key holding a count
    inside: str = ""  # url name of the link in the same group whose page has this one as a tab: the sidebar shows (and
    # lights) that one only. Still a link of its own for roles, plans, personal menus and the menu search, and still
    # shown by itself to a person who may not open the other one.
    gap: bool = False  # starts a new cluster in a long group: the full menu draws a thin line above it


@dataclass
class Group:
    label: str
    icon: str
    links: list = field(default_factory=list)
    when: str = ""  # context flag that must be truthy for the whole group
    single: bool = False  # one sidebar entry opening the first link; the other links are its tabs (still found by
    # the menu search and still lighting the entry, still judged by nav_access / plan lock / sites as links)


ADMIN = frozenset({"admin"})

NAV = [
    # Right under Beranda: the questions an owner asks of the sales (which size, colour, product sells). One entry
    # (user decision 2026-12-11, "combine within one page"): every analysis is a tab of the Analisis page.
    ("Analisis", [
        Group("Analisis", "pie", single=True, links=[
            Link("Analisis penjualan", "merchant-analysis-dashboard"),
            Link("Ringkasan analisis", "merchant-analysis-overview", match=("=/books/analisis/",)),
            Link("Ukuran & varian terlaris", "merchant-size-analysis"),
            Link("Produk: ABC & margin", "merchant-analysis-products"),
            Link("Pelanggan: RFM & retensi", "merchant-analysis-customers"),
            Link("Jam & hari ramai", "merchant-analysis-timing"),
            Link("Sering dibeli bersamaan", "merchant-analysis-baskets"),
            Link("Prakiraan & restock", "merchant-analysis-restock"),
            Link("Laba per channel", "merchant-analysis-channels"),
            Link("Analitik penjualan", "merchant-sales-analytics"),
        ]),
    ]),
    # Three cards in the order of the work (user, 2026-12-28: "rearrange the sidebar so it looks neat"): what is sold and
    # who owes for it, what is bought and kept, then the money and the books. The online shop is one channel among the rest.
    ("Penjualan & pelanggan", [
        Group("Penjualan", "receipt", [
            Link("Ringkasan penjualan", "merchant-sales", match=("=/books/sales/",
                "/books/sales/stats/")),
            Link("Pesanan", "merchant-orders", match=("/books/orders/",)),
            # Creating an invoice is one button on this page (and in "Buat baru"), not a menu item.
            Link("Invoice penjualan", "merchant-sales-invoices",
                match=("/books/sales/invoices/",)),
            Link("Kasir (POS)", "merchant-pos", match=("/books/pos/",)),
            Link("Penawaran", "merchant-quotes", gap=True),
            Link("Pesanan penjualan", "merchant-sales-orders", match=("/books/sales/orders/",)),
            Link("Surat jalan", "merchant-deliveries", match=("/books/sales/deliveries/",)),
            Link("Retur & penukaran", "merchant-returns"),
            Link("Daftar harga", "merchant-price-lists", match=("/books/sales/price-lists/",), gap=True),
            Link("Penjual & komisi", "merchant-salespeople"),
            Link("Rekap produksi", "merchant-production-recap"),
            Link("Impor data", "merchant-import-hub"),
        ]),
        Group("Marketplace", "bag", [
            # One entry (user, 2026-12-28: "combine these"): the upload box, then the money, as tabs of one page.
            Link("Impor & rekonsiliasi", "merchant-marketplace-month"),
            Link("Impor pesanan", "merchant-import", inside="merchant-marketplace-month"),
            Link("Penghasilan & biaya", "merchant-income-import", inside="merchant-marketplace-month"),
            Link("Rekonsiliasi marketplace", "merchant-marketplace-recon", inside="merchant-marketplace-month"),
            Link("Rekonsiliasi penjualan", "merchant-sales-recon", inside="merchant-marketplace-month"),
            Link("Laba per pesanan", "merchant-order-profit"),
            Link("Toko marketplace", "merchant-channels", gap=True),
            Link("Sinkron produk", "merchant-product-sync"),
            Link("Pemetaan SKU", "merchant-sku-map"),
            Link("Stok per channel", "merchant-channel-stock"),
            Link("Kalkulator harga", "merchant-margin-calculator", gap=True),
            Link("Flash sale & kampanye", "merchant-flash-sales"),
            Link("Pembeli marketplace", "merchant-channel-buyers"),
        ]),
        Group("Mitra", "handshake", [
            Link("Daftar mitra", "settlement-partners"),
            Link("Stok di mitra", "partner-stock"),
            Link("Pesanan mitra", "merchant-abshop"),
            Link("Invoice mitra", "merchant-sales-invoices", query="channel=abshop"),
            Link("Settlement", "settlement-list"),
        ]),
        Group("Toko online", "store", when="storefront", links=[
            Link("Status & alamat toko", "merchant-online-store"),
            Link("Tampilan toko", "merchant-settings"),
            Link("Atur banner", "merchant-entity-list", ("slides",)),
            Link("Halaman brand", "merchant-entity-list", ("pages",)),
            Link("Jadwal & pre-order", "merchant-delivery"),
            Link("Pelacakan & pixel", "merchant-tracking"),
            Link("Keranjang tertinggal", "merchant-engagement"),
            Link("Ulasan", "merchant-entity-list", ("reviews",)),
        ]),
        Group("Promosi", "megaphone", when="storefront", links=[
            Link("Flash sale & popup", "merchant-entity-list", ("campaigns",)),
            Link("Produk flash sale", "merchant-entity-list", ("flash-sales",)),
            Link("Voucher", "merchant-entity-list", ("coupons",)),
            Link("Gift card", "merchant-gift-cards"),
            Link("Link kampanye", "merchant-campaign-links"),
            Link("Feed & QR katalog", "merchant-feeds"),
        ]),
        Group("Pelanggan", "users", [
            Link("Semua pelanggan", "merchant-customers", badge="pending_customers_count"),
            Link("Broadcast", "merchant-broadcasts"),
        ]),
        Group("Piutang & pembayaran", "cash", [
            Link("Piutang pelanggan", "merchant-receivables"),
            Link("Terima pembayaran", "merchant-receive-payment",
                match=("/books/sales/receipts/",)),
            Link("Tukar faktur", "merchant-handovers", match=("/books/sales/tukar-faktur/",)),
            Link("Kredit pelanggan", "merchant-customer-credit"),
            Link("Nota kredit", "merchant-credit-notes"),
            Link("Invoice berulang", "merchant-recurring"),
        ]),
    ]),
    ("Pembelian & persediaan", [
        Group("Pembelian", "truck", [
            Link("Ringkasan pembelian", "merchant-purchasing"),
            Link("Usulan pembelian", "merchant-reorder"),
            Link("Pesanan pembelian", "merchant-purchase-orders", match=("/books/accounting/pesanan-pembelian/",)),
            Link("Penerimaan barang", "merchant-goods-receipts", match=("/books/accounting/penerimaan/",)),
            Link("Tagihan supplier", "merchant-bills", match=("/books/accounting/bills/",), gap=True),
            Link("Beli tunai", "merchant-cash-purchase"),
            Link("Baca tagihan otomatis", "merchant-document-scans", match=("/books/accounting/baca-tagihan/",)),
            Link("Nota debit", "merchant-debit-notes", match=("/books/accounting/nota-debit/",)),
            Link("Biaya perolehan", "merchant-landed-costs", match=("/books/accounting/biaya-perolehan/",)),
            Link("Supplier", "merchant-suppliers", match=("/books/accounting/suppliers/",), gap=True),
            Link("Uang muka pembelian", "merchant-supplier-advances", match=("/books/accounting/uang-muka-pembelian/",)),
            Link("Umur utang", "merchant-payables"),
            Link("Piutang & utang valas", "merchant-fx"),
            Link("Transfer antar brand", "merchant-intercompany", match=("/books/accounting/antar-brand/",)),
        ]),
        Group("Stok & produk", "box", [
            Link("Semua produk", "merchant-entity-list", ("products",), match=("/books/products/",)),
            Link("Kategori", "merchant-entity-list", ("categories",)),
            Link("Paket (bundle)", "merchant-bundles"),
            Link("Resep & bahan", "merchant-recipes", match=("/books/resep/",), when="recipes"),
            Link("Satuan barang", "merchant-units"),
            Link("Gabung jadi varian", "merchant-variant-merge"),
            Link("Foto produk", "merchant-entity-list", ("images",)),
            Link("Impor produk", "merchant-product-import"),
            Link("Stok gudang & toko", "merchant-stock", gap=True),
            Link("Stok opname", "merchant-stock-counts", match=("/books/accounting/stok-opname/",)),
            Link("Penyesuaian stok", "merchant-stock-adjustments", match=("/books/accounting/penyesuaian-stok/",)),
            Link("Permintaan stok", "merchant-stock-requests", match=("/books/stock/permintaan/",)),
            Link("Cek kemas pesanan", "merchant-pack-check", match=("/books/stock/cek-kemas/",)),
            Link("Stok minus", "merchant-stock-minus"),
            Link("Lot & kedaluwarsa", "merchant-lots", match=("/books/stock/lot/",)),
            Link("Gudang & outlet", "merchant-entity-list", ("warehouses",), gap=True),
            Link("Lokasi stok", "merchant-entity-list", ("inventory",)),
        ]),
        Group("Laporan persediaan", "layers", [
            Link("Nilai persediaan", "merchant-inventory-value"),
            Link("Riwayat stok", "merchant-stock-log"),
            Link("Kartu stok", "merchant-stock-card"),
            Link("Posisi stok per tanggal", "merchant-stock-position"),
            Link("Mutasi persediaan", "merchant-inventory-mutation"),
            Link("Stok lambat bergerak", "merchant-slow-moving"),
            Link("Penutupan persediaan", "merchant-inventory-close"),
        ]),
    ]),
    ("Keuangan", [
        Group("Kas & bank", "bank", [
            Link("Kas & bank", "merchant-bank-accounts", match=("/books/accounting/cash/",)),
            Link("Pusat rekonsiliasi", "merchant-recon-center"),
            Link("Giro & cek", "merchant-giros", match=("/books/giro/",)),
            Link("Posisi uang", "merchant-money-position"),
            Link("Proyeksi kas", "merchant-cash-forecast"),
            Link("Biaya operasional", "merchant-expenses", gap=True),
            Link("Pencairan dana", "merchant-payouts"),
            Link("Pinjaman", "merchant-loans", match=("/books/accounting/pinjaman/",)),
            Link("Penggajian", "merchant-payroll", match=("/books/penggajian/",)),
            Link("Saldo pembayaran Patuhdata", "merchant-platform-balance", when="uses_platform_gateway"),
        ]),
        Group("Laporan keuangan", "bar-chart", [
            Link("Laba rugi", "merchant-profit-loss"),
            Link("Neraca", "merchant-balance-sheet"),
            Link("Arus kas", "merchant-cash-flow"),
            Link("Neraca saldo", "merchant-trial-balance"),
            Link("Buku besar & neraca saldo", "merchant-finance"),
            Link("Laporan kuartal", "merchant-quarter-report"),
            Link("Laporan keuangan lengkap", "merchant-full-statements"),
            Link("Penjualan semua channel", "merchant-sales-overview", gap=True),
            Link("Penjualan bulanan", "merchant-sales-report"),
            Link("Penjualan rinci & laba kotor", "merchant-sales-detail"),
            Link("Rekap invoice per channel", "merchant-channel-recap"),
            Link("Ekspor data penjualan", "merchant-sales-export"),
        ]),
        Group("Pajak", "percent", [
            Link("PPN & PPh", "merchant-tax"),
            Link("Kalender pajak", "merchant-tax-calendar"),
            Link("SPT Masa PPN", "merchant-spt-ppn"),
            Link("Pajak marketplace", "merchant-marketplace-tax"),
            Link("SPT Tahunan badan", "merchant-spt-tahunan"),
            Link("PPh dipotong", "merchant-withholdings", match=("/books/tax/pph/",)),
        ]),
        Group("Buku besar", "book", [
            Link("Ringkasan", "merchant-accounting", match=("=/books/accounting/",)),
            Link("Jurnal", "merchant-journal-list"),
            Link("Jurnal umum", "merchant-journal-new"),
            Link("Jurnal penyesuaian", "merchant-adjustments"),
            Link("Bagan akun", "merchant-chart-of-accounts", gap=True),
            Link("Saldo awal", "merchant-opening-balances"),
            Link("Aset tetap", "merchant-assets"),
            Link("Anggaran", "merchant-budget", match=("/books/accounting/budget/",)),
            Link("Pusat biaya", "merchant-cost-centers"),
        ]),
        Group("Tutup buku & kontrol", "lock", [
            Link("Tutup bulan", "merchant-month-close"),
            Link("Pemeriksaan pembukuan", "merchant-books-checks"),
            Link("Tutup buku", "merchant-year-close"),
            Link("Persetujuan", "merchant-approvals", badge="approvals_pending"),
        ]),
        # Several companies of one owner. The tax board also serves a consultant whose clients share no group.
        Group("Grup perusahaan", "building", [
            Link("Laporan konsolidasi", "merchant-consolidation", when="group"),
            Link("Transaksi antar perusahaan", "merchant-ic-entries", when="group"),
            Link("Struktur grup", "merchant-group-structure", when="group"),
            Link("Bagan akun grup", "merchant-group-accounts", when="group"),
            Link("Papan pajak grup", "merchant-group-tax", when="many_companies"),
        ]),
    ]),
    ("", [
        Group("Pengaturan", "sliders", [
            # A bookkeeper or tax consultant keeping several companies' books sees all of them on one page.
            Link("Semua perusahaan", "merchant-portfolio", match=("/books/klien/",), when="many_companies"),
            # The company's address, logo and footer on every buyer document: a setting, open to every package.
            Link("Tampilan invoice", "merchant-invoice-style", roles=permission_roles("invoice.style")),
            Link("Label & struk", "merchant-print-layouts", roles=permission_roles("print.layouts"), match=("/books/cetak/",)),
            Link("Mata uang", "merchant-currency-settings", roles=ADMIN),
            Link("Pembayaran", "merchant-payment-settings"),
            # Shipping methods serve manual orders and courier booking too, not only the online shop.
            Link("Pengiriman", "merchant-entity-list", ("shipping",), match=("/books/shipping-areas/",)),
            Link("WhatsApp", "merchant-whatsapp", roles=ADMIN, gap=True),
            Link("Integrasi", "merchant-integrations"),
            Link("API", "merchant-api-keys", roles=permission_roles("api.manage")),
            Link("Staf & akses", "merchant-staff", roles=ADMIN, match=("/books/staff/",), gap=True),
            Link("Hak akses", "merchant-access", roles=ADMIN),
            Link("Privasi pembeli", "merchant-privacy", roles=permission_roles("privacy.manage")),
            Link("Log aktivitas", "merchant-activity", roles=ADMIN),
            Link("Paket langganan", "merchant-billing"),
        ]),
    ]),
]

# "Menu ringkas" (the default sidebar): the pages a small company uses every week. Everything else is one
# click away under "Menu lengkap", stays in the menu search, and shows anyway while it is the page you are on.
CORE = {
    "Analisis": {"Analisis penjualan", "Ringkasan analisis", "Ukuran & varian terlaris", "Prakiraan & restock"},
    "Penjualan": {"Ringkasan penjualan", "Pesanan", "Invoice penjualan", "Retur & penukaran", "Impor data"},
    "Piutang & pembayaran": {"Piutang pelanggan", "Terima pembayaran"},
    "Pembelian": {"Tagihan supplier", "Beli tunai", "Supplier"},
    "Kas & bank": {"Kas & bank", "Pusat rekonsiliasi", "Posisi uang", "Biaya operasional", "Pencairan dana"},
    "Stok & produk": {"Semua produk", "Resep & bahan", "Kategori", "Stok gudang & toko", "Impor produk"},
    "Laporan persediaan": {"Riwayat stok", "Kartu stok", "Posisi stok per tanggal"},
    "Tutup buku & kontrol": {"Tutup bulan"},
    "Laporan keuangan": {"Laba rugi", "Neraca", "Arus kas", "Laporan keuangan lengkap"},
    "Pajak": {"PPN & PPh", "Pajak marketplace"},
    "Grup perusahaan": {"Laporan konsolidasi", "Transaksi antar perusahaan", "Papan pajak grup"},
    "Marketplace": {"Impor & rekonsiliasi", "Impor pesanan", "Penghasilan & biaya", "Rekonsiliasi marketplace",
        "Rekonsiliasi penjualan", "Laba per pesanan", "Toko marketplace", "Flash sale & kampanye"},
    "Mitra": {"Daftar mitra", "Settlement"},
    "Pelanggan": {"Semua pelanggan"},
    "Pengaturan": {"Semua perusahaan", "Pembayaran", "Staf & akses", "Paket langganan"},
}
# Roles whose work is the full ledger start on "Menu lengkap".
FULL_MENU_ROLES = ("accountant", "finance")  # menu default only, not a permission


# The header "Buat baru" menu: every document a person starts by hand, grouped like the sidebar.
# ``query`` lands on a list page with its dialog open (``?buka=<dialog id>``, see _dialog_js.html).
# A sale is always an invoice: there is no "Pesanan" here on purpose (tests pin it).
CREATE = [
    ("Penjualan", [
        ("Invoice", "merchant-invoice-new", "file", (), "", "sales.edit"),
        ("Impor penjualan dari Excel", "merchant-invoice-batch", "upload", (), "", "sales.edit"),
        ("Penawaran", "merchant-quote-new", "note", (), "", "sales.edit"),
        ("Pesanan penjualan", "merchant-sales-order-new", "clipboard", (), "", "sales.edit"),
        ("Invoice berulang", "merchant-recurring-new", "calendar", (), "", "sales.edit"),
        ("Terima pembayaran", "merchant-receive-payment", "cash", (), "", "sales.edit"),
        ("Nota kredit", "merchant-credit-notes", "undo", (), "", "sales.edit"),  # picks the invoice first
        ("Retur barang", "merchant-returns", "undo", (), "buka=ret-start", "returns.manage"),
        ("Tukar barang", "merchant-returns", "swap", (), "jenis=tukar&buka=ret-start", "sales.edit"),
        ("Pelanggan", "merchant-customers", "users", (), "buka=customer-dialog", "customers.edit"),
        ("Daftar harga", "merchant-price-lists", "tag", (), "buka=price-list-dialog", "sales.edit"),
    ]),
    ("Pembelian", [
        ("Pesanan pembelian", "merchant-purchase-order-new", "clipboard", (), "", "purchase.order"),
        ("Penerimaan barang", "merchant-goods-receipt-new", "box", (), "", "stock.receive"),
        ("Beli tunai", "merchant-cash-purchase", "cash", (), "", "purchase.cash"),
        ("Tagihan supplier", "merchant-bill-new", "truck", (), "", "books.edit"),
        ("Baca tagihan (foto/PDF)", "merchant-document-scans", "file", (), "", "documents.read"),
        ("Uang muka pembelian", "merchant-supplier-advances", "cash", (), "buka=adv-dialog", "books.edit"),
        ("Nota debit", "merchant-debit-notes", "undo", (), "", "books.edit"),  # picks the bill first
        ("Supplier", "merchant-suppliers", "handshake", (), "buka=add-supplier", "books.edit"),
    ]),
    ("Kas & bank", [
        ("Biaya operasional", "merchant-expenses", "wallet", (), "buka=expense-dialog", "books.edit"),
        ("Terima uang", "merchant-cash-new", "arrow-in", (), "kind=receive", "books.edit"),
        ("Kirim uang", "merchant-cash-new", "arrow-out", (), "kind=spend", "books.edit"),
        ("Transfer antar rekening", "merchant-cash-new", "swap", (), "kind=transfer", "books.edit"),
        ("Pinjaman", "merchant-loans", "bank", (), "buka=loan-dialog", "books.edit"),
    ]),
    ("Persediaan", [
        ("Produk", "merchant-entity-new", "tag", ("products",), "", "catalog.edit"),
        ("Stok opname", "merchant-stock-counts", "layers", (), "", "stock.count"),
        ("Penyesuaian stok", "merchant-stock-adjustment-new", "layers", (), "", "stock.adjust"),
        ("Permintaan stok", "merchant-stock-request-new", "truck", (), "", "stock.request"),
        ("Transfer antar brand", "merchant-intercompany-new", "swap", (), "", "intercompany.create"),
        ("Impor produk", "merchant-product-import", "upload", (), "", "catalog.edit"),
        ("Impor pesanan marketplace", "merchant-import", "upload", (), "", "channels.manage"),
    ]),
    ("Akuntansi", [
        ("Jurnal umum", "merchant-journal-new", "book", (), "", "books.edit"),
        ("Jurnal penyesuaian", "merchant-adjustments", "book", (), "", "books.edit"),
        ("Aset tetap", "merchant-assets", "bank", (), "buka=asset-dialog", "books.edit"),
        ("Saldo awal", "merchant-opening-balances", "clipboard", (), "", "books.edit"),
    ]),
]


def _url(name, args=()):
    try:
        return reverse(name, args=args)
    except NoReverseMatch:
        return None


def _score(link, path, href, query):
    """How specifically this link claims the current page (0: not at all)."""
    if link.query:
        wanted = dict(part.split("=", 1) for part in link.query.split("&"))
        if any(query.get(key) != value for key, value in wanted.items()):
            return 0
    best = 0
    for prefix in (href, *link.match):
        if prefix.startswith("="):
            if path == prefix[1:]:
                best = max(best, len(prefix) + 1000)
        elif path.startswith(prefix):
            best = max(best, len(prefix))
    return best + (500 if best and link.query else 0)


def link_key(link):
    """How ``nav_access.REFUSED`` names a link."""
    return link.url + ("/" + "/".join(map(str, link.args)) if link.args else "") + (f"?{link.query}" if link.query else "")


def build_nav(context):
    request = context.get("request")
    path = request.path if request else ""
    query = request.GET if request else {}
    role = context.get("merchant_role", "")
    store = context.get("merchant_store")
    from django.conf import settings
    mine = list(context.get("merchant_stores") or ())
    organization = getattr(store, "organization_id", None)
    from apps.kitchen.services import in_use
    flags = {"storefront": settings.STOREFRONT_ENABLED, "recipes": bool(store) and in_use(store), "many_companies": len(mine) > 1,
        "group": bool(organization) and sum(s.organization_id == organization for s in mine) > 1, "uses_platform_gateway": bool(store and getattr(getattr(
        store, "payment_settings", None), "use_platform_gateway", False))}
    from apps.orders.nav_access import REFUSED
    # A cashier never reaches a back-office page (their sign-in and every page they use live at
    # /kasir/, see apps/pos/views.py), so this sidebar is never built for that role; nothing to
    # special-case here.
    refused = REFUSED.get(context.get("merchant_real_role", ""), frozenset())
    from apps.billing.modules import full_books, link_open
    everything = full_books(store)
    from apps.shops import sites
    user = getattr(request, "user", None)
    site_only = bool(store and user and sites.limited(user, store))   # limited to some locations: site pages only
    from apps.shops import staff_menus
    menu = staff_menus.allowed(user, store) if store and user else None   # the owner chose this person's menus
    sections, best, active = [], 0, None
    for title, groups in NAV:
        built_groups = []
        for group in groups:
            links, gap = [], False
            if group.when and not flags.get(group.when):
                continue
            for link in group.links:
                gap = gap or link.gap      # the first link of the cluster this person may open carries its line
                if link.roles and role not in link.roles:
                    continue
                if link_key(link) in refused:
                    continue
                if not everything and not link_open(group.label, link):
                    continue
                if site_only and link_key(link) not in sites.SITE_LINKS:
                    continue
                if menu is not None and link_key(link) not in menu:
                    continue
                if link.when and not flags.get(link.when):
                    continue
                href = _url(link.url, link.args)
                if href is None:
                    continue
                badge = context.get(link.badge) if link.badge else None
                item = {"label": link.label, "href": href + (f"?{link.query}" if link.query else ""),
                    "badge": badge, "active": False, "url": link.url, "inside": link.inside, "tab": False, "gap": gap and bool(links),
                    "core": link.label in CORE.get(group.label, ()) or bool(badge)}
                score = _score(link, path, href, query)
                if score > best:
                    best, active = score, item
                links.append(item)
                gap = False
            for item in links:
                page = next((other for other in links if other["url"] == item["inside"]), None) if item["inside"] else None
                if page is not None:
                    item["tab"] = True
                    if active is item:
                        active = page
            if links and group.single:
                entry = {"label": group.label, "href": links[0]["href"], "badge": None, "active": False, "core": True}
                if active is not None and any(item is active for item in links):
                    active = entry
                built_groups.append({"label": group.label, "icon": group.icon, "links": [entry], "single": True,
                    "tabs": links, "core": True})
            elif links:
                built_groups.append({"label": group.label, "icon": group.icon, "links": links,
                    "core": any(item["core"] for item in links)})
        if built_groups:
            sections.append({"title": title, "groups": built_groups,
                "titled": bool(title) and len(built_groups) > 1,   # one group names its card by itself
                "core": any(group["core"] for group in built_groups),
                "single": all(group.get("single") for group in built_groups)})
    if active:
        active["active"] = True
    for section in sections:
        for group in section["groups"]:
            group["open"] = any(item["active"] for item in group["links"])
            group["active"] = group["open"]
        section["active"] = any(group["active"] for group in section["groups"])
    return sections


@register.inclusion_tag("merchant/_nav.html", takes_context=True)
def merchant_nav(context):
    request = context.get("request")
    role = context.get("merchant_real_role", "") or context.get("merchant_role", "")
    from apps.shops import staff_menus
    store, user = context.get("merchant_store"), getattr(request, "user", None)
    menu = staff_menus.allowed(user, store) if store and user else None
    return {"sections": build_nav(context), "show_home": menu is None or staff_menus.HOME in menu,
        "home_active": bool(request and request.path == "/books/"),
        "home_href": _url("merchant-dashboard"),
        "default_mode": "full" if role in FULL_MENU_ROLES or menu is not None else "simple",
        "picked_menu": menu is not None}   # a hand-picked menu is shown whole, without the short/full switch


@register.inclusion_tag("merchant/_create_menu.html", takes_context=True)
def merchant_create_menu(context):
    """Only what this person may start, by the permission key each entry names (the owner is an admin)."""
    from apps.shops.permissions import holds
    role = context.get("merchant_real_role", "")
    role = "admin" if role == "owner" else role
    from apps.billing.modules import full_books, path_open
    store = context.get("merchant_store")
    everything = full_books(store)
    from apps.shops import sites
    request = context.get("request")
    user = getattr(request, "user", None)
    site_only = bool(store and user and sites.limited(user, store))
    from apps.shops import staff_menus
    menu = staff_menus.allowed(user, store) if store and user else None
    groups = []
    for title, entries in CREATE:
        items = [{"label": label, "href": href + (f"?{query}" if query else ""), "icon": icon}
            for label, name, icon, args, query, permission in entries
            if holds(role, permission) and (href := _url(name, args)) and (everything or path_open(href))
            and (not site_only or sites.page_open(href, name))
            and (menu is None or staff_menus.page_open(menu, href, name))]
        if items:
            groups.append({"title": title, "items": items})
    return {"groups": groups}


@register.simple_tag
def tour_json():
    """The guided tours (``start_guide.TOURS``) for ``static/js/tour.js``, safe inside a <script> element."""
    from django.utils.safestring import mark_safe

    from apps.orders.start_guide import tours_json
    return mark_safe(tours_json().replace("<", "\\u003c"))



@register.simple_tag(takes_context=True)
def first_use(context, key):
    """``{% first_use "invoices" as fu %}``: the empty-page box of a list the company has never used
    (``start_guide.first_use``), else None, so the page keeps its own "nothing matches this filter" message.
    Shown with ``{% include "merchant/_first_use.html" with box=fu %}``."""
    from apps.orders.start_guide import first_use as build
    request = context.get("request")
    box = build(request, context.get("merchant_store"), key) if request is not None else None
    if box and context.get("merchant_role") in ("viewer", "accountant"):
        box = {**box, "ways": [], "tour": ""}
    return box
