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


# How the company sells (2026-12-21, onboarding item 1), asked once at the top of Mulai di sini and kept on
# ``Store.selling_ways``: the guide then shows only the steps those ways need (marketplace step only for
# marketplace sellers; kasir for a shop with outlets; mitra and termin for those who sell that way). Not asked yet =
# the general guide as before.
WAYS = [
    ("marketplace", "Marketplace", "Shopee, TikTok Shop, Tokopedia, Lazada"),
    ("toko", "Toko fisik / outlet", "pembeli datang, bayar di kasir"),
    ("kuliner", "Rumah makan / kafe / katering", "menu dimasak dari bahan, dengan resep"),
    ("grosir", "Grosir / B2B", "pelanggan langganan, bayar tempo"),
    ("mitra", "Lewat mitra / reseller", "dengan harga mitra khusus"),
    ("langsung", "Langsung", "WhatsApp, Instagram, telepon, website"),
]


def set_ways(store, actor, chosen):
    """Save the ways chosen (unknown keys dropped, page order kept) and log it. A company with recipes keeps "kuliner"."""
    from apps.kitchen.models import Recipe
    from apps.shops.audit import log
    chosen = set(chosen) | ({"kuliner"} if Recipe.objects.filter(store=store).exists() else set())
    ways = [key for key, *_ in WAYS if key in chosen]
    before = list(store.selling_ways or [])
    store.selling_ways = ways
    store.save(update_fields=["selling_ways"])
    log(store, actor, "store.selling_ways_set", store, before=", ".join(before) or "-", after=", ".join(ways) or "-")
    return ways


def steps(request, store):
    from apps.accounting.models import BankAccount
    from apps.billing.modules import allows, full_books
    from apps.catalog.models import Product, Warehouse
    from apps.channels.models import AnalysisDigest, SalesChannel
    from apps.pos.models import PosRegister
    from apps.settlements.models import ConsignmentPartner
    from apps.shops.models import Customer, StoreStaff
    from apps.shops.staff_menus import page_visible
    from apps.tax.models import Invoice, TaxProfile

    from .onboarding import MAIN_ACCOUNT_NAME

    books = full_books(store)
    ways = set(store.selling_ways or [])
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
    places = list(Warehouse.objects.filter(store=store, is_active=True).values_list("address", flat=True))
    out.append(GuideStep("gudang", "Atur gudang & lokasi stok",
        "Stok dihitung per lokasi. Gudang Utama sudah dibuatkan; beri alamatnya, dan tambah setiap gudang, toko "
        "atau outlet yang menyimpan barang, supaya stok, penerimaan barang dan penjualan tercatat di tempat yang "
        "benar.",
        ["Buka Gudang & outlet.", "Ubah Gudang Utama: ganti namanya bila perlu dan isi alamatnya.",
         "Tambah lokasi lain (gudang, toko, outlet). Centang Outlet / cabang untuk toko yang dikunjungi pembeli.",
         "Atur prioritas: lokasi dengan angka terkecil dipakai lebih dulu saat barang keluar."],
        len(places) > 1 or any(a.strip() for a in places), reverse("merchant-entity-list", args=["warehouses"]),
        "Atur gudang", optional="toko" not in ways,
        tip="Hanya satu gudang? Cukup isi alamat Gudang Utama." + (
            " Stok awal per gudang diisi di Saldo awal › Stok per gudang." if books else "")))
    out.append(GuideStep("produk", "Masukkan produk, harga dan harga pokok",
        "Produk dipakai di invoice, kasir dan impor marketplace. Harga pokok (HPP) membuat laba yang dihitung benar.",
        ["Buka Impor produk dan unduh template Excel.",
         "Isi satu baris per SKU: nama, SKU, harga jual, harga pokok, stok. Ukuran/warna: isi kolom sku_induk.",
         "Unggah file, tekan Periksa dulu, perbaiki baris yang merah.", "Tekan Impor."],
        products.exists() and not no_cost, reverse("merchant-product-import"), "Impor produk",
        tip=(f"{no_cost} produk belum punya harga pokok: isi kolom harga pokok lalu impor ulang file yang sama."
             if no_cost else "Hanya beberapa produk? Tambah satu per satu dari Produk › Tambah produk."),
        links=[("Tambah satu produk", reverse("merchant-entity-new", args=["products"]))]))
    if "toko" in ways:
        out.append(GuideStep("kasir", "Siapkan kasir di outlet",
            "Setiap outlet punya laci kas sendiri; penjualan di kasir mengurangi stok outlet itu dan tercatat di "
            "pembukuan, dan selisih kas saat tutup shift terlihat.",
            ["Di Gudang & outlet, centang Outlet / cabang pada toko yang dikunjungi pembeli.",
             "Buka Kasir (POS) dan buat kasir (laci kas) untuk setiap outlet.",
             "Tambah akun kasir per outlet di bagian Kasir per outlet.",
             "Kasir masuk di alamat kasir dan membuka shift dengan modal awal."],
            PosRegister.objects.filter(store=store, is_active=True).exists(), reverse("merchant-pos"),
            "Buka Kasir (POS)"))
    out.append(GuideStep("marketplace", "Hubungkan toko marketplace",
        "Pesanan Shopee, TikTok Shop, Tokopedia dan Lazada masuk sebagai penjualan, stok berkurang otomatis, dan "
        "potongan marketplace tercatat.",
        ["Buka Marketplace dan tambah toko Anda (satu per toko).",
         "Di Seller Center, unduh file pesanan (Pesanan Saya › Ekspor).",
         "Buka Impor pesanan, pilih tokonya, unggah file, tekan Periksa dulu lalu Impor.",
         "Setelah dana cair, unggah file Penghasilan agar biaya dan pencairan tercatat."],
        shops > 0, reverse("merchant-channels"), "Tambah toko marketplace", optional="marketplace" not in ways,
        links=[("Impor pesanan", reverse("merchant-import"))]))
    if ways and "marketplace" not in ways:
        out.pop()
    if "mitra" in ways:
        out.append(GuideStep("mitra", "Tambah mitra dan harga mitra",
            "Penjualan ke mitra memakai harga mitra, dan Rekonsiliasi penjualan menunjukkan baris yang menyimpang "
            "dari harga itu serta sisa tagihan setiap mitra.",
            ["Buka Mitra dan tambah setiap mitra / reseller.", "Isi Harga mitra di produk (atau per mitra).",
             "Saat menjual, di Buat invoice pilih Jual ke mitra; harganya terisi sendiri."],
            ConsignmentPartner.objects.filter(store=store).exists(), reverse("settlement-partners"),
            "Tambah mitra"))
    if "grosir" in ways:
        out.append(GuideStep("termin", "Masukkan pelanggan langganan",
            "Termin pembayaran dan batas kredit per pelanggan membuat jatuh tempo, pengingat tagihan dan tahan "
            "kredit berjalan otomatis.",
            ["Buka Impor pelanggan dan unduh template Excel.",
             "Isi nama, telepon, alamat, NPWP, termin (hari) dan batas kredit setiap pelanggan.",
             "Unggah, periksa, lalu impor. Satu per satu juga bisa dari Tambah pelanggan."],
            Customer.objects.filter(store=store, payment_terms_days__isnull=False).exists(),
            reverse("merchant-customer-import"), "Impor pelanggan",
            links=[("Tambah pelanggan", reverse("merchant-customer-new"))]))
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
    ("Dari mana saya tahu semuanya cocok?", ("Marketplace › Impor & rekonsiliasi › Semua penjualan untuk penjualan dan uangnya; "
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
    "gudang": [_page(("merchant-entity-list", "warehouses"), "Gudang & outlet",
        "Ganti nama Gudang Utama, isi alamatnya, dan tambah gudang, toko atau outlet lain di sini.")],
    "produk": [_page("merchant-product-import", "Impor produk",
        "Unduh template Excel, isi produk dengan harga pokoknya, lalu unggah di sini.")],
    "kasir": [_page("merchant-pos", "Kasir (POS)",
        "Buat kasir (laci kas) untuk setiap outlet dan tambah akun kasirnya di sini.")],
    "mitra": [_page("settlement-partners", "Mitra",
        "Tambah mitra / reseller di sini, lalu isi Harga mitra di produk.")],
    "termin": [_page("merchant-customer-import", "Impor pelanggan",
        "Unduh template, isi pelanggan dengan termin dan batas kreditnya, lalu unggah di sini.")],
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


def _url(route):
    """A route name, or (name, arg) for a page that takes one (Gudang & outlet is an entity list)."""
    return reverse(route[0], args=list(route[1:])) if isinstance(route, tuple) else reverse(route)


def tours_json():
    """The tours with each route as its path, as JSON for the page (built once: it only reverses routes)."""
    global _TOUR_JSON
    if _TOUR_JSON is None:
        import json
        out = {}
        for key, items in TOURS.items():
            out[key] = [{**{k: v for k, v in item.items() if k != "route"}, "url": _url(item["route"])}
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


def setup_widget_due(request, store, real_role):
    """Whether the page should load the floating checklist: no query, so every page can ask (the checklist itself
    is fetched after the page, ``merchant-setup-widget``, so a new company's pages stay as quick as any other)."""
    from datetime import timedelta

    from django.utils import timezone
    return not (store is None or real_role not in ("owner", "admin") or request.user.is_superuser
                or getattr(store, "is_demo", False)
                or timezone.now() - store.created_at > timedelta(days=NEW_COMPANY_DAYS)
                or request.path == reverse("merchant-start-guide"))


def setup_widget(request, store, real_role):
    """The floating checklist's figures, or None when it should not show (old company, demo, someone who does not
    set the company up, a partner's visit, the guide page itself, every main step done)."""
    if not setup_widget_due(request, store, real_role):
        return None
    items = steps(request, store)
    required = [s for s in items if not s.optional]
    done = sum(1 for s in required if s.done)
    if not required or done == len(required):
        return None
    upcoming = next((s for s in required if not s.done), None)
    return {"steps": items, "done": done, "required": len(required), "next": upcoming,
            "pct": round(done * 100 / len(required)), "tours": TOURS}


# Empty pages point the way (2026-12-21, onboarding item 3): a list the company has never used shows what it is for
# and the ways to fill it (type one, import a file), each shown only when the plan and the person's menu open it,
# plus "Tunjukkan" for the guide step's tour. A list that is empty only because of a filter keeps its own message.
FIRST_USE = {
    "invoices": ("file", "Belum ada penjualan",
        "Setiap invoice mengurangi stok dan mencatat penjualan, HPP dan pajaknya di pembukuan.",
        [("Buat invoice", "merchant-invoice-new"), ("Impor penjualan dari Excel", "merchant-invoice-batch"),
         ("Impor pesanan marketplace", "merchant-import")], "jual"),
    "products": ("box", "Belum ada produk",
        "Produk dengan harga jual dan harga pokok dipakai di invoice, kasir dan impor marketplace.",
        [("Impor produk dari Excel", "merchant-product-import"), ("Tambah satu produk", ("merchant-entity-new",
         "products"))], "produk"),
    "customers": ("users", "Belum ada pelanggan",
        ("Pelanggan dibuat otomatis dari invoice dan pesanan. Pelanggan langganan bisa dimasukkan dulu dengan "
        "termin, batas kredit dan daftar harganya."),
        [("Impor pelanggan dari Excel", "merchant-customer-import"), ("Tambah pelanggan", "merchant-customer-new"),
         ("Buat invoice", "merchant-invoice-new")], ""),
    "suppliers": ("truck", "Belum ada supplier",
        ("Supplier dipakai di pesanan pembelian, penerimaan barang dan tagihan, sehingga utang dan stok masuk "
        "tercatat."),
        [("Impor supplier dari Excel", "merchant-supplier-import"), ("Buat tagihan", "merchant-bill-new")], ""),
}

_FIRST_USE_MODELS = {"invoices": ("tax", "Invoice"), "products": ("catalog", "Product"),
                     "customers": ("shops", "Customer"), "suppliers": ("accounting", "Supplier")}
# Who may do each first step; a person without the permission is not offered the button.
_FIRST_USE_NEEDS = {"merchant-invoice-new": "sales.edit", "merchant-invoice-batch": "sales.edit",
    "merchant-import": "channels.manage", "merchant-product-import": "catalog.edit", "merchant-entity-new": "catalog.edit",
    "merchant-customer-import": "customers.edit", "merchant-customer-new": "customers.edit",
    "merchant-supplier-import": "books.edit", "merchant-bill-new": "books.edit"}


def first_use(request, store, key):
    """The empty-page box for ``key``, or None once the company holds any such record (one query)."""
    from django.apps import apps

    from apps.billing.modules import allows
    from apps.shops.permissions import can
    from apps.shops.staff_menus import page_visible
    if store is None or key not in FIRST_USE:
        return None
    if apps.get_model(*_FIRST_USE_MODELS[key]).objects.filter(store=store).exists():
        return None
    icon, title, text, actions, tour = FIRST_USE[key]
    ways = []
    for label, route in actions:
        url = _url(route)
        needs = _FIRST_USE_NEEDS[route if isinstance(route, str) else route[0]]
        if can(request.user, store, needs) and allows(store, url) and page_visible(request, store, url):
            ways.append({"label": label, "url": url})
    return {"icon": icon, "title": title, "text": text, "ways": ways, "tour": tour if tour in TOURS else "",
            "guide": reverse("merchant-start-guide")}


# Coba dulu dengan data contoh (2026-12-21, onboarding item 4): a person setting up a new company may open a practice
# company (``demo_company.build``: 75 days of sample sales, purchases, bank lines) as its admin, to try anything
# without touching their own books. One per person: pressing again opens the same one. It is ``is_demo``, so it
# never counts as a client, is never billed and sends no email; they switch back with the company picker.
def practice_company(user):
    from apps.shops.models import Store
    return Store.objects.filter(is_demo=True, staff_members__user=user, staff_members__role="admin").first()


def open_practice(store, user):
    """The person's practice company, made now when they have none. Returns (store, made)."""
    from apps.shops import demo_company, rls
    from apps.shops.audit import log
    from apps.shops.models import StoreStaff
    existing = practice_company(user)
    if existing is not None:
        return existing, False
    with rls.system():   # a company that does not exist yet is outside this request's own
        practice = demo_company.build(name=f"Latihan {store.name}"[:60], actor=user, reseller=store.reseller)
    StoreStaff.objects.create(store=practice, user=user, role="admin")
    log(store, user, "store.practice_opened", store, practice=practice.name)
    return practice, True
