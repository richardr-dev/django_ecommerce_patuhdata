"""Mulai di sini (2026-12-20, user: "set the onboarding so the client can onboard themselves like maybe the
tutorial with the indonesian step by step on how to"): one page that walks a new company through setting up, in
the order a shop does it, each step with why it matters, how to do it step by step, and the button to the page
that does it. Every step is ticked from the company's own data (like ``books_setup_steps`` on Beranda), so it is
right however the person got there, and a step whose page this person or plan cannot open is left out.
Reads only."""
from dataclasses import dataclass, field

from django.urls import reverse


@dataclass
class GuideStep:
    key: str
    title: str
    why: str
    how: list
    done: bool
    url: str
    action: str
    optional: bool = False
    tip: str = ""
    links: list = field(default_factory=list)   # [(label, url)] for related pages


def steps(request, store):
    from apps.accounting.models import BankAccount
    from apps.billing.modules import allows, full_books
    from apps.catalog.models import Product
    from apps.channels.models import AnalysisDigest, SalesChannel
    from apps.shops.models import StoreStaff
    from apps.shops.staff_menus import page_visible
    from apps.tax.models import Invoice, TaxProfile

    from .onboarding import MAIN_ACCOUNT_NAME

    books = full_books(store)
    profile = TaxProfile.objects.filter(store=store).first()
    products = Product.objects.filter(store=store, is_active=True, is_digital=False)
    no_cost = products.filter(cost_price__isnull=True).count()
    accounts = list(BankAccount.objects.filter(store=store, is_active=True).values_list("name", flat=True))
    shops = SalesChannel.objects.filter(store=store).count()
    sold = Invoice.objects.filter(store=store).exclude(status=Invoice.STATUS_VOID).exists()

    out = [
        GuideStep("profil", "Lengkapi data perusahaan",
            "Nama, alamat dan logo perusahaan tercetak di setiap invoice, surat jalan dan nota yang dilihat pembeli.",
            ["Buka Tampilan invoice.", "Isi alamat perusahaan (sesuai NPWP bila ada).",
             "Unggah logo (PNG/JPG, maks. 2 MB) dan pilih warna invoice.", "Tekan Simpan, lalu lihat contohnya."],
            bool(profile and profile.address), reverse("merchant-invoice-style"), "Buka Tampilan invoice",
            tip="Belum punya logo? Lewati dulu: huruf depan nama perusahaan dipakai sebagai gantinya."),
    ]
    if books:
        out.append(GuideStep("pajak", "Periksa profil pajak",
            "Menentukan pajak yang dihitung otomatis: PPh Final 0,5% atau tarif umum, dan PPN bila PKP.",
            ["Buka PPN & PPh.", "Pilih orang pribadi atau badan usaha.",
             "Pilih PPh Final UMKM 0,5% (omzet di bawah Rp4,8 miliar setahun) atau tarif umum.",
             "Centang PKP hanya bila perusahaan sudah dikukuhkan sebagai Pengusaha Kena Pajak.",
             "Isi NPWP 16 digit (atau NIK), lalu Simpan."],
            bool(profile and profile.npwp), reverse("merchant-tax"), "Isi profil pajak",
            tip="Ragu PKP atau bukan? Tanyakan konsultan pajak Anda; bisa diubah nanti sebelum ada transaksi PPN."))
        out.append(GuideStep("bank", "Catat kas & rekening bank",
            "Setiap uang masuk dan keluar dicatat ke rekening yang benar, sehingga saldo di sistem sama dengan "
            "rekening koran.",
            ["Buka Rekening kas & bank.", "Tambah setiap rekening bank usaha (nama bank dan 4 digit terakhir).",
             "Tambah laci kas dan e-wallet (QRIS, GoPay, OVO) yang menerima uang usaha.",
             "Saldonya diisi nanti di langkah Saldo awal."],
            len(accounts) > 1 or bool(accounts and accounts[0] != MAIN_ACCOUNT_NAME),
            reverse("merchant-bank-accounts"), "Tambah rekening"))
    out.append(GuideStep("produk", "Masukkan produk, harga dan harga pokok",
        "Produk dipakai di invoice, kasir dan impor marketplace. Harga pokok (HPP) membuat laba yang dihitung benar.",
        ["Buka Impor produk dan unduh template Excel.",
         "Isi satu baris per SKU: nama, SKU, harga jual, harga pokok, stok. Ukuran/warna: isi kolom sku_induk.",
         "Unggah file, tekan Periksa dulu, perbaiki baris yang merah.", "Tekan Impor."],
        products.exists() and not no_cost, reverse("merchant-product-import"), "Impor produk",
        tip=(f"{no_cost} produk belum punya harga pokok: isi kolom harga pokok lalu impor ulang file yang sama."
             if no_cost else "Hanya beberapa produk? Tambah satu per satu dari Produk › Tambah produk."),
        links=[("Tambah satu produk", reverse("merchant-entity-new", args=["products"]))]))
    out.append(GuideStep("marketplace", "Hubungkan toko marketplace",
        "Pesanan Shopee, TikTok Shop, Tokopedia dan Lazada masuk sebagai penjualan, stok berkurang otomatis, dan "
        "potongan marketplace tercatat.",
        ["Buka Marketplace dan tambah toko Anda (satu per toko).",
         "Di Seller Center, unduh file pesanan (Pesanan Saya › Ekspor).",
         "Buka Impor pesanan, pilih tokonya, unggah file, tekan Periksa dulu lalu Impor.",
         "Setelah dana cair, unggah file Penghasilan agar biaya dan pencairan tercatat."],
        shops > 0, reverse("merchant-channels"), "Tambah toko marketplace", optional=True,
        links=[("Impor pesanan", reverse("merchant-import"))]))
    if books:
        from apps.accounting import opening
        out.append(GuideStep("saldo", "Isi saldo awal",
            "Hari pertama Anda memakai sistem: uang di kas dan bank, piutang, utang dan stok saat itu. Tanpa ini "
            "neraca dan laba belum benar.",
            ["Tentukan tanggal mulai, biasanya awal bulan (mis. 1 Januari).",
             "Buka Saldo awal dan isi tanggalnya.", "Isi saldo setiap rekening bank dan kas pada tanggal itu.",
             "Nilai stok dihitung otomatis dari produk. Piutang dan utang bisa per invoice / per tagihan.",
             "Tekan Simpan."],
            opening.existing(store) is not None, reverse("merchant-opening-balances"), "Isi saldo awal",
            tip="Pindah dari sistem lama? Unggah Neraca saldo dari sistem lama di halaman Saldo awal."))
    out.append(GuideStep("jual", "Catat penjualan pertama",
        "Setiap penjualan otomatis mengurangi stok dan mencatat penjualan, HPP dan pajaknya di pembukuan.",
        ["Buka Buat invoice.", "Ketik nama pembeli (atau pilih pelanggan).",
         "Ketik nama atau SKU produk, isi jumlah; harga terisi otomatis.",
         "Pilih Lunas (dan rekening penerima) atau Tempo, lalu Simpan.",
         "Kirim invoice lewat WhatsApp dari halaman invoice."],
        sold, reverse("merchant-invoice-new"), "Buat invoice",
        tip="Penjualan sudah tercatat di Excel? Pakai Impor penjualan dari Excel.",
        links=[("Impor penjualan dari Excel", reverse("merchant-invoice-batch"))]))
    out.append(GuideStep("staf", "Undang staf",
        "Setiap orang punya akun sendiri dengan peran (admin, keuangan, gudang, kasir), jadi semua perubahan "
        "tercatat atas nama yang benar.",
        ["Buka Staf & akses.", "Tekan Undang staf, isi nama dan email atau nomor WhatsApp.",
         "Pilih perannya. Bila perlu, batasi menu dan lokasi yang boleh dibuka.",
         "Kirim link undangan; staf membuat kata sandinya sendiri."],
        StoreStaff.objects.filter(store=store).exclude(user=store.owner).exclude(user__is_superuser=True).exists(),
        reverse("merchant-staff"), "Undang staf", optional=True))
    digest = AnalysisDigest.objects.filter(store=store).first()
    out.append(GuideStep("email", "Terima ringkasan penjualan bulanan",
        "Setiap tanggal 1, pemilik menerima email penjualan bulan lalu per marketplace, mitra dan penjualan "
        "langsung, dibanding bulan sebelumnya, dan uangnya ada di mana.",
        ["Buka Ringkasan analisis, bagian Ringkasan lewat email.", "Centang Kirim otomatis, pilih Bulanan.",
         "Periksa alamat email penerima, tekan Simpan.", "Tekan Kirim contoh sekarang untuk melihat isinya."],
        bool(digest and digest.enabled), reverse("merchant-analysis-overview") + "#ringkasan-mingguan",
        "Atur email bulanan", optional=True))
    return [step for step in out if allows(store, step.url.split("#")[0])
        and page_visible(request, store, step.url.split("#")[0])]


FAQ = [
    ("Saya salah memasukkan invoice, bagaimana?", ("Buka invoice itu. Selama belum dibayar, tekan Ubah. Bila "
     "sudah terbit dan terkunci, pakai Lainnya › Batalkan & terbitkan ulang; pembukuan dikoreksi otomatis.")),
    ("Stok saya berbeda dengan di gudang.", ("Pakai Stok opname untuk menghitung ulang, atau Penyesuaian stok "
     "untuk barang rusak, hilang atau sampel. Jangan mengubah angka stok langsung.")),
    ("Bagaimana dengan barang yang diretur pembeli?", ("Buka invoicenya, tekan Retur / tukar, pilih barang dan "
     "kondisinya. Nota kredit, stok dan pembukuan dibuat sekaligus.")),
    ("Saya jual lewat mitra dengan harga khusus.", ("Buat mitranya di Mitra, isi Harga mitra di produk, lalu di "
     "Buat invoice pilih Jual ke mitra. Rekonsiliasi penjualan menunjukkan baris yang di atas harga mitra.")),
    ("Dari mana saya tahu semuanya cocok?", ("Penjualan › Rekonsiliasi penjualan untuk penjualan dan uangnya; "
     "Akuntansi › Tutup buku & kontrol untuk seluruh pembukuan.")),
    ("Perlu bantuan?", ("Hubungi partner yang memasang sistem ini untuk Anda. Mereka bisa membuka perusahaan Anda "
     "untuk membantu; setiap perubahan tercatat atas nama mereka.")),
]


# Tur panduan (2026-12-21, user: "like the guidance step by step with the black transparent with the circling the
# buttons"): each guide step has a tour that dims the screen, rings the field or button to use and says what to do,
# page by page (``static/js/tour.js``). A step names its page by route; off that page the tour rings the sidebar
# link to it (or offers "Buka halaman"). ``target`` is a CSS selector list (the first visible match is ringed; a
# form field is ringed with its label); ``click`` = the tour moves on when the person presses the ringed element.
# Missing targets are skipped, so a page change never traps anyone in a tour.
def _t(route, target, title, text, click=False, wrap="", optional=False):
    """``optional``: skipped when the page has no such element (e.g. Lokasi with one warehouse); any other missing
    target shows its card in the middle of the screen."""
    return {"route": route, "target": target, "title": title, "text": text, "click": click, "wrap": wrap,
            "optional": optional}


def _page(route, title, text):
    """A guide that only points to a page: its sidebar link is ringed (or "Buka halaman"), and it ends there."""
    return {"route": route, "target": "", "title": title, "text": text, "click": False, "wrap": "", "optional": False}


TOURS = {
    "intro": [
        _t("merchant-dashboard", "#pd-nav", "Menu utama",
           "Semua halaman ada di menu ini, dikelompokkan seperti program akuntansi: Penjualan, Pembelian, Kas & "
           "bank, Stok, Akuntansi, Pajak. Menu dimulai ringkas; tekan Tampilkan menu lengkap di bawahnya bila perlu."),
        _t("merchant-dashboard", "#pd-search-input", "Cari apa saja",
           "Ketik nama menu, nomor invoice, pelanggan atau produk. Pintasannya: tekan / di keyboard."),
        _t("merchant-dashboard", ".create-menu > summary", "Buat baru",
           "Invoice, tagihan supplier, uang masuk dan keluar, retur: semua dokumen baru dimulai dari tombol ini."),
        _t("merchant-dashboard", ".pd-user > summary", "Akun Anda",
           "Paket langganan, keamanan akun dan halaman Mulai di sini ada di menu akun ini."),
        _t("merchant-dashboard", "[data-tour=setup]", "Siapkan pembukuan",
           "Langkah persiapan dicentang sendiri begitu datanya ada. Ikuti dari atas ke bawah.", optional=True),
        _t("merchant-start-guide", ".ms-progress", "Mulai di sini",
           "Halaman ini memandu langkah demi langkah. Tekan Tunjukkan caranya di setiap langkah, dan layar akan "
           "menunjuk tombol yang perlu ditekan."),
    ],
    # Each setup step only points to its page (2026-12-21, user: "guide to only pointing this to the page, no
    # need to onboard it"): the menu item is ringed, the page opens, the guide ends. No walk through the fields.
    "profil": [_page("merchant-invoice-style", "Tampilan invoice",
        "Isi alamat dan logo perusahaan di sini; keduanya tercetak di setiap invoice.")],
    "pajak": [_page("merchant-tax", "PPN & PPh",
        "Profil pajak ada di sini: jenis wajib pajak, tarif PPh, PKP dan NPWP.")],
    "bank": [_page("merchant-bank-accounts", "Kas & bank",
        "Tambah rekening bank, laci kas dan e-wallet usaha di sini.")],
    "produk": [_page("merchant-product-import", "Impor produk",
        "Unduh template Excel, isi produk dengan harga pokoknya, lalu unggah di sini.")],
    "marketplace": [_page("merchant-channels", "Toko marketplace",
        "Tambah toko Shopee, TikTok Shop, Tokopedia atau Lazada Anda di sini.")],
    "saldo": [_page("merchant-opening-balances", "Saldo awal",
        "Isi tanggal mulai dan saldo kas, bank, piutang dan utang pada hari itu.")],
    "jual": [_page("merchant-invoice-new", "Buat invoice",
        "Buat invoice penjualan pertama di sini: pembeli, barang, lalu simpan.")],
    "staf": [_page("merchant-staff", "Staf & akses",
        "Undang staf dan pilih perannya di sini.")],
    "email": [_page("merchant-analysis-overview", "Ringkasan analisis",
        "Atur email ringkasan penjualan bulanan di bagian Ringkasan lewat email.")],
}

_TOUR_JSON = None


def tours_json():
    """The tours with each route as its path, as JSON for the page (built once: it only reverses routes)."""
    global _TOUR_JSON
    if _TOUR_JSON is None:
        import json
        out = {}
        for key, items in TOURS.items():
            out[key] = [{**{k: v for k, v in item.items() if k != "route"}, "url": reverse(item["route"])}
                        for item in items]
        out["_guide"] = reverse("merchant-start-guide")
        _TOUR_JSON = json.dumps(out, ensure_ascii=False)
    return _TOUR_JSON


# Only for people who are new (2026-12-21, user: "only check if the user is new"): the short tour starts by itself
# for an account made in the last NEW_USER_DAYS, and the "Siapkan perusahaan" checklist follows the owner and
# admins page to page while the company is younger than NEW_COMPANY_DAYS and its main steps are not done. Older
# accounts and companies (PT Sinar and every client already running) see neither unless they open Mulai di sini.
NEW_USER_DAYS = 14
NEW_COMPANY_DAYS = 30


def is_new_user(user):
    from datetime import timedelta

    from django.utils import timezone
    joined = getattr(user, "date_joined", None)
    return bool(joined and not user.is_superuser and timezone.now() - joined <= timedelta(days=NEW_USER_DAYS))


def setup_widget(request, store, real_role):
    """The floating checklist's figures, or None when it should not show (old company, demo, someone who does not
    set the company up, a partner's visit, the guide page itself, every main step done). Its queries run only
    for a new company."""
    from datetime import timedelta

    from django.utils import timezone
    if (real_role not in ("owner", "admin") or request.user.is_superuser or getattr(store, "is_demo", False)
            or timezone.now() - store.created_at > timedelta(days=NEW_COMPANY_DAYS)
            or request.path == reverse("merchant-start-guide")):
        return None
    items = steps(request, store)
    required = [s for s in items if not s.optional]
    done = sum(1 for s in required if s.done)
    if not required or done == len(required):
        return None
    upcoming = next((s for s in required if not s.done), None)
    return {"steps": items, "done": done, "required": len(required), "next": upcoming,
            "pct": round(done * 100 / len(required)), "tours": TOURS}
