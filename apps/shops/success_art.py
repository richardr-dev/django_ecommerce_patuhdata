"""Which drawing belongs to a success message (static/img/art). Pure: it reads the message, nothing else.

A message about undoing something never gets the check stamp. Work that ends a job (a month closed, an import, the
opening balance, payroll, a shop connected) is a *moment*: a banner that stays until the next page. The rest passes by."""
import re

UNDONE = re.compile(r"\b(dibatalkan|dihapus|dibuang|dicabut|diputus|ditolak|dimatikan|dinonaktifkan|dihentikan|diabaikan|"
    r"dikeluarkan|dibalik|dilepas|diakhiri)\b", re.IGNORECASE)
MOMENTS = [
    ("book", re.compile(r"^(Pembukuan sampai .* ditutup|Tahun \d{4} ditutup|Saldo awal .*(dicatat|diposting))", re.IGNORECASE)),
    ("import", re.compile(r"^Impor selesai", re.IGNORECASE)),
    ("money", re.compile(r"^Penggajian diposting", re.IGNORECASE)),
    ("shop", re.compile(r"^(Toko (Shopee|TikTok Shop) terhubung|\S.* terhubung\. SKU)", re.IGNORECASE)),
]
SHIPPED = re.compile(r"\b(resi|surat jalan|kurir|barang dikirim)\b", re.IGNORECASE)
SUBJECTS = {                                       # the word that comes first in the message decides
    "money": r"pembayaran|dibayar|penerimaan|kas|gaji|penggajian|uang|pencairan|dana|setoran|disetor|refund|rekening|"
        r"angsuran|pinjaman|kredit pelanggan|kredit|gift card",
    "calendar": r"ppn|pph\w*|pajak|npwp|jadwal\w*|kewajiban|kalender|bpjs|target",
    "match": r"dicocokkan|cocok|pencocokan|dipetakan|pemetaan",
    "import": r"impor|mutasi baru",
    "box": r"barang|stok|sku|produk|satuan|retur|lot|kemasan|harga|persediaan|ukuran",
    "book": r"jurnal|akun|anggaran|shift|tahun|buku|pembukuan|aset|biaya|penyusutan|pusat biaya|amortisasi|saldo",
    "person": r"pelanggan|supplier|staf|karyawan|mitra|akses|peran|penjual|partner|pengguna|kata sandi",
    "invoice": r"invoice|tagihan|nota|penawaran|pesanan|bill|struk|draft",
    "shop": r"toko|outlet|register|kampanye|kasir",
}
WORDS = re.compile("|".join(f"(?P<{name}>\\b(?:{words})\\b)" for name, words in SUBJECTS.items()), re.IGNORECASE)
NAMES = {*SUBJECTS, "truck", "undone", "done", "calm", "empty", "locked"}


def pick(message):
    text = str(message)
    moment, name = False, ""
    if UNDONE.search(text):
        name = "undone"
    else:
        name = next((art for art, rule in MOMENTS if rule.search(text)), "")
        moment = bool(name)
    if not name:
        found = WORDS.search(text)
        name = "truck" if SHIPPED.search(text) else found.lastgroup if found else "done"
    title, detail = text, ""
    if moment and not hasattr(message.message if hasattr(message, "message") else message, "__html__"):
        title, _, detail = text.partition(". ")            # a message with links in it is shown whole
    return {"name": name, "moment": moment, "title": title.rstrip("."), "detail": detail}
