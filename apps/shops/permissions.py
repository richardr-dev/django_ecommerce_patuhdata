"""Hak akses: the one table of who may do what.

Every module used to declare its own role sets (``EDIT_ROLES = {"admin", "finance"}``) and they drifted.
Now they are all derived from ``MATRIX``: a view asks for ``roles("books.edit")`` and the "Hak akses"
page prints this same table, so what an owner reads is what the server enforces. The store owner
always passes, and ``accountant`` is read-only everywhere (see ``orders.views._require_roles``).

Segregation of duties is separate from roles: ``maker_may_not_check`` stops one person from both
creating and paying a bill, unless nobody else could (a one-person store is never locked out)."""

ROLE_LABELS = {"admin": "Admin", "manager": "Manajer", "finance": "Keuangan", "ops": "Operasional",
    "warehouse": "Gudang", "customer_service": "Layanan pelanggan", "viewer": "Pelihat",
    "bookkeeper": "Akuntan", "ar_staff": "Staf piutang (AR)", "ap_staff": "Staf utang (AP)",
    "tax_staff": "Staf pajak", "cashier": "Kasir", "accountant": "Auditor"}
ROLE_ORDER = ["admin", "manager", "finance", "bookkeeper", "ar_staff", "ap_staff", "tax_staff", "ops", "warehouse",
    "cashier", "customer_service", "viewer", "accountant"]

# The accounting roles were added after the screens were written, and the screens decide which buttons to
# show from a handful of older role names. Each accounting role therefore *looks* like one of those on
# screen, while the server checks its own row of MATRIX: a button it may not use answers 404.
SCREEN_ROLE = {"bookkeeper": "finance", "ar_staff": "finance", "ap_staff": "finance", "tax_staff": "finance",
    "accountant": "viewer", "cashier": "viewer"}  # a cashier works on the register screen, not the back office

# permission -> (group, label, roles). Reading financial pages by `accountant` is granted in
# `_require_roles` for anything `viewer` or `finance` can read; it never writes.
MATRIX = {
    "books.view": ("Pembukuan", "Melihat laporan, jurnal, utang, dan piutang", {"admin", "manager", "finance", "viewer", "bookkeeper", "ar_staff", "ap_staff", "tax_staff"}),
    "books.edit": ("Pembukuan", "Mencatat tagihan, pembayaran, biaya, jurnal, dan menerima barang ke tagihan", {"admin", "finance", "bookkeeper", "ap_staff"}),
    "approval.decide": ("Pembukuan", "Menyetujui permintaan bernilai besar", {"admin", "manager", "finance"}),
    "period.close": ("Pembukuan", "Menutup periode dan tahun buku", {"admin", "finance", "bookkeeper"}),
    "period.reopen": ("Pembukuan", "Membuka kembali tahun yang ditutup", {"admin"}),
    "intercompany.create": ("Pembukuan", "Transfer barang dan transaksi antar perusahaan dalam grup", {"admin"}),
    "group.manage": ("Pembukuan", "Mengatur kepemilikan dan akun bersama grup perusahaan", {"admin"}),
    "payroll.view": ("Penggajian", "Melihat karyawan, gaji, dan slip gaji", {"admin", "finance", "bookkeeper"}),
    "payroll.edit": ("Penggajian", "Mengubah data karyawan, menyusun, memposting, dan membayar gaji", {"admin", "finance"}),
    "settings.currency": ("Pembukuan", "Mengatur mata uang pembukuan", {"admin"}),
    "tax.view": ("Pajak", "Melihat PPN, PPh, dan lembar kerja pajak", {"admin", "manager", "finance", "viewer", "bookkeeper", "tax_staff"}),
    "tax.edit": ("Pajak", "Mengubah profil pajak dan menyetor PPh", {"admin", "finance", "bookkeeper", "tax_staff"}),
    "sales.view": ("Penjualan", "Melihat invoice, penawaran, dan penerimaan", {"admin", "manager", "ops", "finance", "viewer", "bookkeeper", "ar_staff", "tax_staff"}),
    "sales.edit": ("Penjualan", "Membuat dan mengubah invoice dan penawaran", {"admin", "manager", "ops", "finance", "bookkeeper", "ar_staff"}),
    "sales.credit": ("Penjualan", "Mengatur batas kredit pelanggan dan menjual kredit melewatinya", {"admin", "manager", "finance"}),
    "sales.commission": ("Penjualan", "Membukukan dan membayar komisi penjual", {"admin", "manager", "finance"}),
    "sales.backdate": ("Penjualan", "Membuat invoice bertanggal mundur melewati batas", {"admin", "manager", "finance"}),
    "sales.rules": ("Penjualan", "Mengatur aturan invoice (kunci invoice setelah terbit)", {"admin"}),
    "sales.discount_override": ("Penjualan", "Mengatur batas diskon invoice dan memberi diskon di atasnya", {"admin", "manager"}),
    "invoice.style": ("Penjualan", "Mengatur alamat perusahaan, logo, dan tampilan invoice", {"admin", "manager", "finance"}),
    "returns.manage": ("Penjualan", "Mencatat, memeriksa, dan menyelesaikan retur barang", {"admin", "manager", "ops"}),
    "orders.manage": ("Penjualan", "Membuat dan mengubah pesanan manual", {"admin", "manager", "ops", "customer_service"}),
    "giftcards.manage": ("Penjualan", "Mengelola kartu hadiah", {"admin", "manager", "customer_service"}),
    "settlement.manage": ("Mitra", "Settlement dan pembayaran mitra", {"admin", "manager", "finance"}),
    "settlement.prices": ("Mitra", "Mengubah harga khusus mitra", {"admin", "manager"}),
    "settlement.view": ("Mitra", "Melihat settlement mitra", {"admin", "manager", "finance", "viewer", "bookkeeper"}),
    "catalog.edit": ("Stok", "Menambah dan mengubah produk, kategori, gudang, dan impor produk", {"admin", "manager", "ops"}),
    "stock.fulfil": ("Stok", "Memproses pesanan dan stok keluar", {"admin", "manager", "ops", "warehouse"}),
    "purchase.order": ("Stok", "Membuat dan menutup pesanan pembelian ke supplier", {"admin", "manager", "finance", "ops", "bookkeeper", "ap_staff"}),
    "stock.count": ("Stok", "Membuat dan mengisi hasil stok opname", {"admin", "manager", "ops", "warehouse"}),
    "stock.count_approve": ("Stok", "Menyetujui stok opname dan mencatat selisihnya", {"admin", "manager", "finance"}),
    "stock.recipe": ("Stok", "Membuat dan mengubah resep menu, melihat biaya bahan dan pemakaiannya", {"admin", "manager", "ops"}),
    "stock.cook": ("Stok", "Mencatat masakan yang dibuat dari resep", {"admin", "manager", "ops", "warehouse"}),
    "stock.adjust": ("Stok", "Membuat penyesuaian stok (rusak, hilang, sampel, koreksi) yang dibukukan", {"admin", "manager", "ops", "warehouse"}),
    "stock.adjust_void": ("Stok", "Membatalkan penyesuaian stok", {"admin", "manager", "finance"}),
    "stock.request": ("Stok", "Meminta stok dari gudang lain dan menerima kiriman", {"admin", "manager", "ops", "warehouse"}),
    "stock.request_approve": ("Stok", "Menyetujui atau menolak permintaan stok antar gudang", {"admin", "manager"}),
    "sales.pack_check": ("Stok", "Memeriksa kemasan pesanan dengan memindai barang sebelum dikirim", {"admin", "manager", "ops", "warehouse"}),
    "stock.send": ("Stok", "Mengirim barang untuk permintaan stok yang disetujui", {"admin", "manager", "ops", "warehouse"}),
    "stock.oversell": ("Stok", "Menjual melebihi stok (stok minus), bila toko mengizinkannya", {"admin", "manager"}),
    "purchase.landed_cost": ("Stok", "Mengalokasikan ongkos angkut / bea masuk ke harga pokok barang (landed cost)",
        {"admin", "manager", "finance", "bookkeeper", "ap_staff"}),
    "documents.read": ("Pembukuan", "Membaca tagihan supplier otomatis (OCR, memakai kredit)", {"admin", "finance", "bookkeeper", "ap_staff"}),
    "purchase.cash": ("Stok", "Beli tunai: barang masuk stok dan dibayar dari kas sekaligus", {"admin", "finance", "bookkeeper", "ap_staff"}),
    "stock.receive": ("Stok", "Menerima barang dari supplier", {"admin", "manager", "finance", "warehouse", "bookkeeper", "ap_staff"}),
    # Kasir (POS): the register sells through the one invoice service; see docs/pos-architecture.md. A cashier
    # may void only their own receipt while the shift is open (the service checks it); after the close a
    # mistake is a credit note, which needs pos.refund.
    "pos.sell": ("Kasir", "Menjual di kasir (POS) outlet tempatnya bertugas", {"admin", "manager", "ops", "cashier"}),
    "pos.shift": ("Kasir", "Membuka dan menutup shift kasir dengan hitung kas", {"admin", "manager", "cashier"}),
    "pos.shift_approve": ("Kasir", "Menyetujui selisih kas penutupan shift", {"admin", "manager", "finance"}),
    "pos.void": ("Kasir", "Membatalkan struk dalam shift yang masih terbuka", {"admin", "manager", "cashier"}),
    "pos.refund": ("Kasir", "Retur dan refund di kasir (nota kredit dari laci)", {"admin", "manager"}),
    "pos.discount_override": ("Kasir", "Memberi diskon di atas batas outlet atau mengubah harga", {"admin", "manager"}),
    "pos.settings": ("Kasir", "Mengatur outlet, register, dan struk", {"admin", "manager"}),
    "customers.view": ("Pelanggan", "Melihat pelanggan dan segmen", {"admin", "manager", "ops", "customer_service", "viewer", "ar_staff"}),
    "customers.edit": ("Pelanggan", "Mengubah pelanggan", {"admin", "manager", "customer_service"}),
    "customers.contacts": ("Pelanggan", "Melihat nomor HP, email, dan alamat kirim pembeli secara lengkap",
        {"admin", "manager", "finance", "bookkeeper", "ar_staff", "ops", "warehouse", "customer_service"}),
    "privacy.manage": ("Pelanggan", "Mengatur berapa lama kontak pembeli disimpan dan menghapus data satu pembeli", {"admin"}),
    "customers.broadcast": ("Pelanggan", "Mengirim siaran ke pelanggan", {"admin", "manager"}),
    "channels.manage": ("Marketplace", "Impor pesanan dan kelola channel", {"admin", "manager", "ops"}),
    "channels.mapping": ("Marketplace", "Memetakan SKU marketplace", {"admin", "manager", "ops"}),
    "channels.income": ("Marketplace", "Impor laporan penghasilan", {"admin", "finance", "bookkeeper"}),
    "reports.view": ("Laporan", "Melihat laporan penjualan dan margin", {"admin", "manager", "finance", "ops", "viewer", "bookkeeper", "ar_staff", "ap_staff", "tax_staff"}),
    "analysis.digest": ("Laporan", "Mengatur ringkasan analisis mingguan lewat email", {"admin", "manager"}),
    "recap.view": ("Laporan", "Melihat rekap pengiriman", {"admin", "manager", "ops", "warehouse", "customer_service", "viewer"}),
    "print.layouts": ("Pengaturan", "Mengatur desain label dan struk", {"admin", "manager", "ops"}),
    "settings.manage": ("Pengaturan", "Mengubah pengaturan toko dan pengiriman", {"admin", "manager"}),
    "billing.manage": ("Pengaturan", "Mengelola langganan dan tagihan platform", {"admin", "finance"}),
    "staff.manage": ("Pengaturan", "Mengundang staf dan mengubah peran", {"admin"}),
    # Not an action: the roles a company's "Wajibkan verifikasi dua langkah" applies to (with the owner).
    "security.two_factor": ("Pengaturan", "Wajib verifikasi dua langkah bila perusahaan mewajibkannya",
        {"admin", "manager", "finance"}),
    "api.manage": ("Pengaturan", "Membuat dan mencabut kunci API integrasi", {"admin"}),
}


def screen_role(role):
    """The role name the templates and the sidebar should see for ``role``."""
    return SCREEN_ROLE.get(role, role)


def roles(permission):
    """The roles that hold ``permission`` (a frozenset, so a module cannot change it by accident)."""
    return frozenset(MATRIX[permission][2])


def holds(role, permission):
    return role in MATRIX[permission][2]


def role_of(user, store):
    """``"owner"``, a staff role, or ``None``."""
    if store.owner_id == user.id:
        return "owner"
    member = store.staff_members.filter(user=user).first()
    return member.role if member else None


def can(user, store, permission):
    role = role_of(user, store)
    return role == "owner" or (role is not None and holds(role, permission))


def holders(store, permission):
    """Users who can perform ``permission``: the owner and staff whose role holds it."""
    users = {store.owner}
    users |= {m.user for m in store.staff_members.filter(role__in=roles(permission)).select_related("user")}
    return users


def maker_may_not_check(store, actor, maker, permission="books.edit"):
    """True when ``actor`` would be checking their own work: they made the document and someone
    else could do the checking. A store with nobody else is never blocked."""
    if maker is None or actor.id != getattr(maker, "id", maker):
        return False
    return bool(holders(store, permission) - {actor})


def grouped():
    """The matrix for display: ``[(group, [(permission, label, {role: bool})])]``."""
    out = {}
    for permission, (group, label, allowed) in MATRIX.items():
        out.setdefault(group, []).append((permission, label, {r: r in allowed for r in ROLE_ORDER}))
    return list(out.items())
