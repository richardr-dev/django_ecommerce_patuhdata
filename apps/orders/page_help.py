"""Bantuan (2026-12-21, onboarding items 5 and 6: help on every page, and a WhatsApp line to whoever helps the
company): the top bar's "?" opens a panel fetched for the page being looked at (the top bar is outside ``<main>``, so
it is not redrawn on soft navigation and asks for the current path each time it opens). The page is named by the
sidebar link that claims it, so detail pages and forms get their list's help. Reads only."""
from urllib.parse import quote

# Per sidebar link label: what the page is for, and what a person usually does there. Two sentences at most.
PAGE_HELP = {
    "Beranda": ("Ringkasan hari ini: uang di kas & bank, piutang, utang, laba bulan ini, dan daftar Perlu tindakan.",
                "Mulai dari Perlu tindakan: setiap baris membuka halaman yang menyelesaikannya."),
    "Dasbor analisis": ("Penjualan semua channel dalam satu halaman: produk, varian, ukuran, pelanggan dan stok.",
                        "Pilih periode dan saringan di atas; klik baris mana pun untuk melihat rinciannya."),
    "Ringkasan penjualan": ("Penjualan per channel dan per bulan, dengan uangnya sudah diterima atau belum.", ""),
    "Pesanan": ("Antrean pesanan yang dikemas dan dikirim sendiri (toko online, manual, kasir).",
                "Pesanan marketplace ada di Invoice penjualan; marketplace yang mengirim paketnya."),
    "Invoice penjualan": (("Semua penjualan dari setiap channel. Invoice mengurangi stok dan mencatat penjualan, HPP "
                          "dan pajaknya."), "Buat invoice satu per satu, Banyak invoice, atau impor dari Excel."),
    "Retur & penukaran": ("Barang yang dikembalikan atau ditukar pembeli.",
                          ("Tekan Retur / tukar, cari invoicenya, pilih barang dan kondisinya. Nota kredit dan stok "
                          "dibuat sekaligus.")),
    "Rekonsiliasi penjualan": (("Penjualan sebulan per marketplace, mitra dan penjualan langsung, dan uangnya ada di "
                               "mana."), "Lihat bagian Yang perlu dicek untuk baris yang tidak cocok."),
    "Impor data": ("Semua impor di satu tempat, masing-masing dengan template Excel-nya.",
                   "Unduh template, isi, unggah, tekan Periksa dulu, lalu Impor."),
    "Kasir (POS)": ("Laci kas dan kasir per outlet.", "Kasir berjualan di alamat kasir, bukan di halaman ini."),
    "Piutang pelanggan": ("Siapa yang belum membayar, sudah berapa lama, dan pengingat otomatisnya.",
                          "Tekan nama pelanggan untuk rekeningnya, atau Terima pembayaran."),
    "Terima pembayaran": ("Uang dari pelanggan untuk satu atau beberapa invoice sekaligus.", ""),
    "Ringkasan pembelian": ("Alur pembelian: usulan, pesanan, penerimaan barang, tagihan, bayar.",
                            "Setiap kotak menunjukkan apa yang menunggu di langkah itu."),
    "Tagihan supplier": ("Faktur dari supplier: utang usaha, PPN masukan dan barang yang masuk.",
                         "Buat tagihan, atau buat dari Penerimaan barang bila barang datang lebih dulu."),
    "Beli tunai": ("Barang dibeli dan dibayar saat itu juga: stok masuk dan uang keluar dalam satu langkah.", ""),
    "Baca tagihan otomatis": ("Foto atau PDF faktur supplier dibaca otomatis menjadi tagihan. Memakai kredit.",
                              "Periksa hasilnya sebelum menyimpan; supplier dan SKU diingat untuk lain kali."),
    "Supplier": ("Daftar vendor dan sisa utang ke masing-masing.", ""),
    "Kas & bank": ("Rekening bank, laci kas dan e-wallet, dengan uang masuk, keluar, transfer dan rekonsiliasi.",
                   "Buka rekening untuk mencatat mutasi atau mengimpor rekening koran."),
    "Pusat rekonsiliasi": ("Apakah saldo bank sama dengan pembukuan, per rekening.",
                           "Selisih belum terjelaskan selain nol berarti ada mutasi yang hilang atau dobel."),
    "Biaya operasional": ("Pengeluaran sehari-hari: sewa, listrik, gaji harian, ongkir.", ""),
    "Semua produk": ("Katalog: produk, varian/ukuran, harga jual dan harga pokok.",
                     "Harga pokok membuat laba benar; isi dari Impor produk bila banyak."),
    "Stok gudang": ("Stok per SKU dan per lokasi: fisik, dipesan, tersedia, nilai.",
                    "Ubah stok selalu lewat tombol Ubah (tercatat sebagai penyesuaian), jangan menulis angka saja."),
    "Stok opname": ("Hitung ulang stok fisik; selisihnya dicatat setelah disetujui.", ""),
    "Penyesuaian stok": ("Barang rusak, hilang, sampel, diambil pemilik, atau ditemukan.", ""),
    "Gudang & outlet": ("Lokasi tempat stok disimpan: gudang, toko, outlet.",
                        "Isi alamatnya; centang Outlet / cabang untuk toko yang dikunjungi pembeli."),
    "Impor produk": ("Masukkan atau perbarui banyak produk dari Excel.",
                     "Unduh template, isi satu baris per SKU, unggah, Periksa dulu, lalu Impor."),
    "Ringkasan": ("Ringkasan pembukuan: kas, piutang, utang, laba, dan pemeriksaan.", ""),
    "Saldo awal": ("Posisi perusahaan pada hari pertama memakai sistem: kas, bank, piutang, utang, stok.",
                   "Isi tanggal mulai dulu, lalu saldo setiap rekening."),
    "Pemeriksaan pembukuan": ("Apakah semua angka saling cocok: kas, piutang, utang, stok, pajak.",
                              "Baris merah atau kuning menjelaskan selisihnya dan tempat memperbaikinya."),
    "Tutup bulan": ("Tujuh langkah menutup satu bulan: penjualan, pembelian, uang, stok, pemeriksaan, pajak, lalu kunci.",
                    "Kerjakan dari atas. Setiap baris yang belum beres punya tombol ke halaman yang menyelesaikannya."),
    "Tutup buku": ("Langkah akhir bulan dan akhir tahun; periode yang ditutup tidak bisa diubah lagi.", ""),
    "Laba rugi": ("Penjualan dikurangi HPP dan biaya untuk periode yang dipilih.", ""),
    "Neraca": ("Harta, utang dan modal pada satu tanggal.", ""),
    "PPN & PPh": ("Profil pajak perusahaan dan pajak bulan berjalan.", ""),
    "Bulan marketplace": ("Lima langkah per toko setiap bulan: pesanan, invoice, penghasilan, cek selisih, tutup.",
                          "Ikuti tombol di langkah yang belum hijau."),
    "Toko marketplace": ("Toko Shopee, TikTok Shop, Tokopedia, Lazada Anda, satu baris per toko.",
                         "Tambah toko dulu sebelum mengimpor pesanannya."),
    "Impor pesanan": ("File pesanan dari Seller Center menjadi penjualan dan mengurangi stok.",
                      "Pilih toko, unggah file, Periksa dulu, lalu Impor."),
    "Penghasilan & biaya": ("File penghasilan marketplace: dana cair dan potongan per pesanan.", ""),
    "Rekonsiliasi marketplace": ("Dari terjual sampai masuk bank, per toko: dana dilepas, saldo penjual, ditarik.",
                                 "Ikuti Cara pakai di atas halaman."),
    "Daftar mitra": ("Mitra / reseller yang menjual barang Anda, dengan harga mitra dan tagihannya.", ""),
    "Semua pelanggan": ("Pelanggan dari invoice, pesanan dan marketplace; termin, batas kredit dan riwayatnya.", ""),
    "Staf & akses": ("Siapa saja yang bisa masuk dan apa perannya.",
                     "Undang staf, pilih peran, bila perlu batasi menu dan lokasinya."),
    "Tampilan invoice": ("Alamat, logo, warna dan catatan yang tercetak di invoice.", ""),
    "Paket langganan": ("Paket, masa aktif dan tagihan langganan Anda.", ""),
}


def _link_for(path):
    """(group label, link label) of the sidebar link that claims ``path``, else ("", "")."""
    from apps.billing.modules import _rules
    from apps.orders.templatetags.merchant_nav import NAV, _score
    best, found = 0, None
    for link, href, _open in _rules():
        if link.query:
            continue
        score = _score(link, path, href, {})
        if score > best:
            best, found = score, link
    if found is None:
        return "", ""
    group = next((g.label for _t, groups in NAV for g in groups if found in g.links), "")
    return group, found.label


def helper(store):
    """Who helps this company on WhatsApp: its reseller when it has a phone, else the platform's sales line."""
    from apps.shops.trial import sales_contact
    reseller = getattr(store, "reseller", None) if store else None
    phone, name = "", ""
    if reseller is not None and reseller.is_active and reseller.phone:
        phone, name = reseller.phone, reseller.name
    else:
        phone = sales_contact()["whatsapp"]
    digits = "".join(ch for ch in phone if ch.isdigit())
    if digits.startswith("0"):
        digits = "62" + digits[1:]
    return {"digits": digits, "name": name}


def build(request, store, path):
    from django.urls import reverse
    if path in ("", "/", reverse("merchant-dashboard")):
        group, label = "", "Beranda"
    else:
        group, label = _link_for(path)
    what, how = PAGE_HELP.get(label, ("", ""))
    contact = helper(store)
    wa = ""
    if contact["digits"]:
        page = label or "back office"
        text = f"Halo, saya {request.user.get_full_name() or request.user.username} dari {store.name}. " \
               f"Saya butuh bantuan di halaman {page}."
        wa = f"https://wa.me/{contact['digits']}?text={quote(text)}"
    return {"label": label or "Halaman ini", "group": group, "what": what, "how": how, "wa": wa,
            "wa_name": contact["name"], "guide": reverse("merchant-start-guide"),
            "on_guide": path == reverse("merchant-start-guide")}
