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
