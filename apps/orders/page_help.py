"""Bantuan (2026-12-21, onboarding items 5 and 6: help on every page, and a WhatsApp line to whoever helps the
company): the top bar's "?" opens a panel fetched for the page being looked at (the top bar is outside ``<main>``, so
it is not redrawn on soft navigation and asks for the current path each time it opens). The page is named by the
sidebar link that claims it, so detail pages and forms get their list's help. Reads only."""
from urllib.parse import quote

# Per sidebar link label: what the page is for, and what a person usually does there. Two sentences at most.
PAGE_HELP = {
    "Beranda": ("Ringkasan hari ini: uang di kas & bank, piutang, utang, laba bulan ini, dan daftar Perlu tindakan.",
                "Mulai dari Perlu tindakan: setiap baris membuka halaman yang menyelesaikannya."),
    "Analisis penjualan": ("Penjualan semua channel dalam satu halaman: produk, varian, ukuran, pelanggan dan stok.",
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
    "Bulan marketplace": ("Satu tempat untuk mengunggah semua file Seller Center, dan lima langkah per toko setiap bulan.",
                          "Unggah laporan pesanan dulu, lalu laporan penghasilan. Setelah itu ikuti langkah yang belum hijau."),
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
    "Label & struk": ("Desain label barang, label pengiriman dan struk kasir, serta printer di perangkat ini.",
                      "Buat desain, jadikan utama, sambungkan printer, lalu tes cetak."),
    "Paket langganan": ("Paket, masa aktif dan tagihan langganan Anda.", ""),
    "Ringkasan analisis": ("Satu kartu untuk setiap analisis, dengan prakiraan penjualan 4 minggu ke depan.",
        "Klik kartu untuk membuka rinciannya. Di sini juga ringkasan rutin lewat email diatur."),
    "Ukuran & varian terlaris": ("Ukuran, warna dan produk yang paling banyak terjual, dengan retur dan sisa stoknya.",
        "Pilih periode, lalu klik satu baris untuk melihat trennya."),
    "Produk: ABC & margin": ("Produk A menyumbang 80% penjualan, B 15%, C sisanya, dengan laba kotornya.",
        "Jaga stok produk A; tinjau produk C yang stoknya tidak laku."),
    "Pelanggan: RFM & retensi": ("Kelompok pelanggan menurut kapan terakhir membeli, seberapa sering dan berapa nilainya.",
        "Hubungi kelompok Berisiko lebih dulu, sebelum mereka berhenti membeli."),
    "Jam & hari ramai": ("Hari dan jam pembeli paling sering memesan.",
        "Pakai untuk menentukan jam promosi dan jadwal kerja."),
    "Sering dibeli bersamaan": ("Pasangan produk yang sering ada dalam satu invoice.",
        "Pakai untuk membuat paket atau menawarkan produk kedua."),
    "Prakiraan & restock": ("Perkiraan kapan stok habis dan berapa yang perlu dipesan.",
        "Isi lama pengiriman supplier, lalu mulai dari barang yang segera habis."),
    "Laba per channel": ("Laba setiap channel setelah potongan marketplace, ongkir dan iklan.",
        "Pilih satu channel untuk melihat ke mana penjualannya berkurang."),
    "Analitik penjualan": ("Tren penjualan, channel, pembeli dan daerah.",
        "Pilih periode di atas; angka dibandingkan dengan periode sebelumnya."),
    "Penawaran": ("Penawaran harga untuk calon pembeli. Belum mengubah stok atau pembukuan.",
        "Kirim lewat link atau WhatsApp; setelah disetujui, jadikan pesanan atau invoice."),
    "Pesanan penjualan": ("Pesanan pelanggan yang dikirim bertahap. Stoknya dicadangkan, penjualannya belum dicatat.",
        "Buat surat jalan saat barang dikirim, lalu tagih dari surat jalan itu."),
    "Surat jalan": ("Barang yang sudah dikirim ke pelanggan. Stok berkurang saat surat jalan dibuat.",
        "Buat invoice dari surat jalan yang belum ditagih."),
    "Daftar harga": ("Harga khusus untuk kelompok pelanggan, dan batas diskon invoice.",
        "Buat daftar harga, lalu pilih daftar itu di halaman pelanggan."),
    "Penjual & komisi": ("Penjualan, target dan komisi setiap penjual.",
        "Pilih penjual di invoice; komisi bulan yang sudah selesai bisa dibukukan dan dibayar di sini."),
    "Kredit pelanggan": ("Uang pelanggan yang masih Anda pegang: uang muka, lebih bayar dan sisa retur.",
        "Pakai untuk membayar invoice berikutnya, atau kembalikan uangnya."),
    "Nota kredit": ("Pengurangan invoice karena retur, salah harga atau potongan.",
        "Untuk barang yang kembali, mulai dari Retur / tukar agar stoknya ikut benar."),
    "Invoice berulang": ("Invoice yang terbit sendiri setiap minggu atau bulan, misalnya langganan.",
        "Buat sekali; sistem menerbitkannya pada tanggalnya."),
    "Usulan pembelian": ("Barang di bawah stok minimum, dengan jumlah yang disarankan untuk dipesan.",
        "Atur stok minimum dan maksimum per barang, lalu buat pesanan pembelian dari usulannya."),
    "Pesanan pembelian": ("Pesanan Anda ke supplier. Belum mengubah stok atau utang.",
        "Saat barang datang, terima dari pesanan ini agar jumlahnya bisa dicocokkan."),
    "Penerimaan barang": ("Barang yang datang dari supplier. Stok bertambah meskipun tagihannya belum ada.",
        "Setelah tagihan datang, buat tagihan dari penerimaan ini supaya stok tidak bertambah dua kali."),
    "Uang muka pembelian": ("Uang muka (DP) dan kelebihan bayar yang masih ada di supplier.",
        "Catat saat dibayar, lalu tekan Pakai uang muka di tagihannya."),
    "Nota debit": ("Barang yang dikembalikan ke supplier. Stok dan utang berkurang.",
        "Buat dari halaman tagihan supplier yang bersangkutan."),
    "Biaya perolehan": ("Ongkos angkut dan bea masuk yang dibagikan ke harga pokok barang.",
        "Catat tagihan ongkosnya, lalu bagikan ke penerimaan barangnya."),
    "Umur utang": ("Utang ke setiap supplier menurut lama jatuh temponya.",
        "Dahulukan yang lewat jatuh tempo; beberapa tagihan bisa dibayar sekaligus."),
    "Piutang & utang valas": ("Invoice dan tagihan dalam mata uang asing beserta selisih kursnya.",
        "Di akhir bulan, isi kurs hari itu untuk menilai ulang yang belum lunas."),
    "Transfer antar brand": ("Barang yang dijual dari satu perusahaan Anda ke perusahaan Anda yang lain.",
        "SKU harus ada di kedua perusahaan. Kedua pembukuan tercatat sekaligus."),
    "Posisi uang": ("Semua uang Anda: bank, laci kasir, saldo marketplace, piutang dan utang.",
        "Lihat uang yang bisa dipakai sekarang sebelum membayar hal besar."),
    "Proyeksi kas": ("Perkiraan kas 13 minggu ke depan dari invoice, tagihan, gaji dan pajak.",
        "Bila ada minggu yang minus, tagih lebih cepat atau tunda pembayaran."),
    "Pencairan dana": ("Uang penjualan yang dicairkan marketplace dan payment gateway ke rekening Anda.",
        "Cocokkan pencairan dengan mutasi bank; selisihnya dicatat di Selisih & klaim."),
    "Pinjaman": ("Pinjaman bank dengan jadwal angsuran pokok dan bunga.",
        "Catat pinjamannya sekali, lalu bayar angsuran dari jadwalnya."),
    "Penggajian": ("Gaji bulanan, BPJS dan PPh 21 karyawan.",
        "Susun untuk satu bulan, periksa, posting, lalu bayar."),
    "Kategori": ("Kelompok produk, sampai tiga tingkat.",
        "Kategori dipakai di laporan penjualan dan biaya admin marketplace."),
    "Paket (bundle)": ("Beberapa barang yang dijual sebagai satu paket.",
        "Isi barang dan jumlahnya; stok setiap barang berkurang saat paket terjual."),
    "Satuan barang": ("Satuan besar seperti dus atau lusin untuk barang yang stoknya dihitung per pcs.",
        "Isi jumlah pcs per satuan. Jumlah itu tidak bisa diubah setelah dibuat."),
    "Gabung jadi varian": ("Menggabungkan produk terpisah per ukuran menjadi satu produk dengan varian.",
        "Periksa usulannya sebelum menggabungkan. Stok pindah tanpa mengubah nilai pembukuan."),
    "Lot & kedaluwarsa": ("Stok per lot dengan tanggal kedaluwarsanya.",
        "Aktifkan per produk; barang yang paling cepat kedaluwarsa keluar lebih dulu."),
    "Permintaan stok": ("Permintaan barang dari outlet ke gudang.",
        "Setujui, kirim, lalu outlet menerima. Stok pindah tanpa jurnal."),
    "Cek kemas pesanan": ("Mencocokkan isi paket dengan invoice sebelum dikirim.",
        "Pindai nomor invoice, pesanan atau resi, lalu pindai setiap barang."),
    "Stok minus": ("Barang yang terjual melebihi stok dan masih menunggu diisi.",
        "Terima barangnya; harga pokok dikoreksi otomatis."),
    "Lokasi stok": ("Jumlah barang tanpa varian di setiap gudang.",
        "Untuk mengubah jumlah sehari-hari, pakai Stok gudang."),
    "Foto produk": ("Semua foto produk.",
        "Foto juga bisa ditambah langsung dari halaman produknya."),
    "Nilai persediaan": ("Nilai semua stok menurut harga pokok, dibandingkan dengan pembukuan.",
        "Selisihnya harus nol."),
    "Riwayat stok (masuk / keluar)": ("Setiap barang masuk dan keluar, dengan dokumen dan orangnya.",
        "Saring menurut SKU, gudang atau tanggal untuk mencari penyebab perubahan stok."),
    "Kartu stok": ("Riwayat satu barang: masuk, keluar, saldo dan nilainya.",
        "Cari SKU, lalu pilih ukurannya."),
    "Posisi stok per tanggal": ("Jumlah stok setiap barang pada akhir hari yang Anda pilih.",
        "Pakai tanggal akhir bulan untuk laporan."),
    "Mutasi persediaan": ("Perubahan stok dan nilainya dalam satu periode, menurut penyebabnya.",
        "Pilih periodenya; bisa diunduh ke Excel."),
    "Stok lambat bergerak": ("Barang yang lama tidak terjual dan uang yang tertahan di dalamnya.",
        "Pertimbangkan diskon atau berhenti memesannya."),
    "Penutupan persediaan": ("Hal yang harus beres di stok sebelum bulan ditutup.",
        "Selesaikan baris yang belum beres, lalu lanjut ke Tutup bulan."),
    "Jurnal": ("Semua catatan pembukuan, dibuat otomatis dari dokumennya.",
        "Klik jurnal untuk membuka dokumen asalnya."),
    "Jurnal umum": ("Catatan manual untuk hal yang tidak punya dokumen sendiri.",
        "Jumlah debit dan kredit harus sama. Penjualan dan pembelian tidak dicatat di sini."),
    "Jurnal penyesuaian": ("Biaya dibayar di muka, akrual, jurnal berulang dan cadangan piutang.",
        "Buat sekali; sistem mencatatnya setiap bulan."),
    "Bagan akun": ("Daftar akun pembukuan.",
        "Akun standar sudah tersedia; tambah hanya bila perlu."),
    "Aset tetap": ("Peralatan, kendaraan dan aset lain beserta penyusutannya.",
        "Daftarkan aset saat dibeli; penyusutannya dicatat setiap bulan."),
    "Anggaran": ("Batas biaya per pos, dibandingkan dengan kenyataannya.",
        "Isi anggaran per bulan; Beranda memberi tahu bila hampir habis."),
    "Pusat biaya": ("Pembagian biaya menurut cabang, outlet atau bagian.",
        "Buat pusat biaya, lalu pilih saat mencatat biaya."),
    "Persetujuan": ("Transaksi besar yang menunggu disetujui orang kedua.",
        "Atur batas nilainya di sini. Orang yang meminta tidak bisa menyetujui sendiri."),
    "Arus kas": ("Uang yang benar-benar masuk dan keluar dalam satu periode.",
        "Laba bisa besar walaupun kas turun; bandingkan dengan Laba rugi."),
    "Neraca saldo": ("Saldo setiap akun. Total debit dan kredit harus sama.",
        ""),
    "Buku besar & neraca saldo": ("Transaksi di setiap akun dan saldonya.",
        "Pilih akun untuk melihat rinciannya."),
    "Laporan kuartal": ("Laporan keuangan per tiga bulan.",
        "Pilih tahun dan kuartal; bisa diunduh ke Excel."),
    "Laporan keuangan lengkap": ("Laporan setahun lengkap dengan catatannya. Belum diaudit.",
        "Pilih tahun, lalu unduh PDF untuk bank atau akuntan."),
    "Rekap invoice per channel": ("Jumlah invoice, penjualan dan piutang setiap channel.",
        "Pilih periodenya; bisa diunduh ke CSV."),
    "Ekspor data penjualan": ("Unduhan data penjualan per baris, pesanan dan pembayaran.",
        "Pilih periode, lalu unduh untuk diolah di Excel."),
    "Penjualan semua channel": ("Penjualan, HPP, biaya marketplace, iklan dan margin per channel.",
        "Perhatikan peringatan harga pokok yang kosong sebelum membaca margin."),
    "Penjualan bulanan": ("Penjualan setiap bulan.",
        ""),
    "Penjualan rinci & laba kotor": ("Penjualan dan laba kotor per pelanggan, barang, penjual atau bulan.",
        "Pilih pengelompokannya di atas."),
    "Kalender pajak": ("Pajak dan kewajiban lain perusahaan, dengan tanggal jatuh temponya.",
        "Tambah kewajiban sendiri seperti izin atau RUPS, nyalakan pengingat email, dan tandai yang sudah selesai."),
    "Laporan konsolidasi": ("Laba rugi, neraca, dan arus kas semua perusahaan dalam grup, seperti satu perusahaan.",
        "Isi dulu Struktur grup, lalu periksa tab Eliminasi dan catatan di bawah laporannya."),
    "Transaksi antar perusahaan": ("Pinjaman, biaya ditalangi, jasa, modal, dan dividen antar perusahaan Anda.",
        "Catat sekali di salah satu perusahaan; pembukuan lawannya ikut tercatat."),
    "Struktur grup": ("Siapa memiliki siapa, berapa persen, sejak kapan, dan harga belinya.",
        "Dipakai laporan konsolidasi untuk goodwill dan bagian pemilik lain."),
    "Bagan akun grup": ("Akun yang belum sama antar perusahaan.",
        "Klik Samakan supaya kode, nama, dan tipenya sama di semua perusahaan."),
    "Papan pajak grup": ("Status setor dan lapor pajak semua perusahaan dalam satu bulan.",
        "Klik satu kotak untuk membuka lembar kerja pajak perusahaan itu."),
    "SPT Masa PPN": ("PPN keluaran dan masukan satu bulan, untuk disalin ke Coretax.",
        "Periksa daftarnya, lapor di Coretax, lalu catat setorannya di sini."),
    "Pajak marketplace": ("Penjualan, potongan dan PPh 22 setiap toko marketplace dalam satu bulan.",
        "Bereskan daftar yang perlu dicek, lalu unduh Excel untuk akuntan."),
    "SPT Tahunan badan": ("Perhitungan PPh badan setahun dari laba pembukuan.",
        "Isi koreksi fiskal bersama konsultan pajak sebelum dibukukan."),
    "PPh dipotong": ("PPh yang Anda potong dari karyawan dan vendor.",
        "Setor, lalu buat bukti potongnya."),
    "Sinkron produk": ("Produk dan stok yang seharusnya tampil di setiap toko marketplace.",
        "Toko yang terhubung menerima stok otomatis; yang lain memakai file stok."),
    "Laba per pesanan": ("Laba setiap pesanan setelah HPP, potongan dan ongkir.",
        "Saring Rugi untuk melihat pesanan yang merugi. Tanda * berarti potongannya masih perkiraan."),
    "Kalkulator harga": ("Harga jual minimum di setiap marketplace agar tidak rugi.",
        "Isi tarif biaya toko Anda, lalu lihat produk bertanda Rugi atau Tipis."),
    "Flash sale & kampanye": ("Memeriksa harga dan kuota kampanye sebelum ikut, dan hasilnya sesudahnya.",
        "Tempel SKU, harga dan kuota, lalu periksa. Harga di marketplace tetap Anda ubah sendiri."),
    "Pemetaan SKU": ("SKU marketplace yang belum dikenali sebagai produk Anda.",
        "Pilih produknya sekali; impor berikutnya mengenalinya sendiri."),
    "Stok di mitra": ("Barang titipan yang ada di mitra. Tetap milik Anda sampai terjual.",
        "Catat kiriman dan pengembalian barang di sini."),
    "Pesanan mitra": ("Penjualan ke mitra dan penjualan mitra ke pembelinya.",
        "Saring yang belum ditagih untuk membuat settlement."),
    "Invoice mitra": ("Invoice dari channel mitra.",
        "Saringan Penjualan › Ke mitra menampilkan semua penjualan ke mitra."),
    "Settlement": ("Tagihan berkala ke mitra untuk barang yang sudah terjual.",
        "Pilih mitra dan periode, tagih, lalu catat pembayarannya."),
    "Semua perusahaan": ("Kas, piutang, utang dan pajak semua perusahaan Anda.",
        "Yang paling perlu perhatian ada di atas; klik untuk membukanya."),
    "Mata uang": ("Mata uang pembukuan perusahaan.",
        "Hanya bisa diubah sebelum ada jurnal."),
    "Hak akses": ("Apa yang boleh dilakukan setiap peran.",
        "Untuk mengubah peran seseorang, buka Staf & akses."),
    "Log aktivitas": ("Siapa melakukan apa dan kapan.",
        "Catatan ini tidak bisa diubah atau dihapus."),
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
