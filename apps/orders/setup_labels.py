"""Wording of the generic back-office pages (``merchant/entity_list.html`` and ``entity_form.html``): what a page is
for, what one record is called, and Indonesian labels and help for the fields. Presentation only: nothing here changes
what a form accepts."""
from django import forms

# section: (kicker, what one record is called, one line on what the page is for)
PAGES = {
    "categories": ("Stok & Produk", "kategori", "Kelompokkan produk supaya mudah dicari dan laporan bisa dibaca per kategori."),
    "warehouses": ("Stok & Produk", "gudang / outlet", "Setiap tempat barang disimpan atau dijual. Stok dihitung per lokasi."),
    "inventory": ("Stok & Produk", "lokasi stok", "Jumlah setiap produk di setiap gudang. Yang bisa dijual = stok fisik − dipesan − stok pengaman."),
    "images": ("Stok & Produk", "foto produk", "Semua foto produk. Foto juga bisa ditambah langsung di halaman produknya."),
    "shipping": ("Pengaturan", "cara pengiriman", "Pilihan pengiriman dan tarif tetap untuk pembeli."),
    "coupons": ("Promosi", "voucher", "Kode potongan harga untuk pembeli di toko online."),
    "campaigns": ("Promosi", "kampanye", "Flash sale dan popup di toko online, dengan waktu mulai dan berakhir."),
    "flash-sales": ("Promosi", "produk flash sale", "Produk, harga promo, dan kuota di setiap kampanye."),
    "slides": ("Toko online", "banner", "Gambar yang bergantian di bagian atas toko online."),
    "pages": ("Toko online", "halaman", "Halaman tetap toko online, misalnya Tentang kami."),
    "reviews": ("Toko online", "ulasan", "Ulasan dari pembeli terverifikasi. Pilih mana yang tampil dan balas bila perlu."),
    "subscribers": ("Toko online", "pelanggan newsletter", "Orang yang setuju menerima kabar lewat email."),
}

LABELS = {
    "name": "Nama", "code": "Kode", "image": "Gambar", "mobile_image": "Gambar untuk ponsel", "file": "Unggah foto",
    "url": "Atau alamat foto (URL)", "alt_text": "Keterangan foto", "position": "Urutan tampil", "is_active": "Aktif",
    "warehouse": "Gudang", "on_hand": "Stok fisik", "safety_stock": "Stok pengaman", "provider": "Penyedia",
    "service": "Layanan", "flat_rate": "Tarif", "free_above": "Gratis ongkir mulai belanja", "eta": "Perkiraan tiba",
    "campaign": "Kampanye", "sale_price": "Harga promo", "stock_limit": "Kuota",
    "per_customer_limit": "Maksimal per pembeli", "headline": "Judul", "message": "Isi pesan",
    "coupon_code": "Kode voucher", "button_label": "Tulisan tombol", "link_url": "Alamat tujuan tombol",
    "popup_image": "Gambar popup", "show_countdown": "Tampilkan hitung mundur", "show_popup": "Tampilkan popup",
    "starts_at": "Mulai", "ends_at": "Berakhir", "eyebrow": "Teks kecil di atas judul", "subheadline": "Teks di bawah judul",
    "text_alignment": "Posisi teks", "kind": "Jenis potongan", "value": "Nilai potongan",
    "minimum_spend": "Minimal belanja", "usage_limit": "Batas pemakaian", "title": "Judul", "slug": "Alamat halaman",
    "body": "Isi halaman", "seo_description": "Ringkasan untuk Google", "show_in_header": "Tampilkan di menu atas",
    "show_in_footer": "Tampilkan di bagian bawah", "is_published": "Tampilkan ke pembeli",
}
HELP = {
    "position": "Angka kecil tampil lebih dulu.",
    "eta": "Mis. 2–3 hari.",
    "free_above": "Kosongkan bila tidak ada gratis ongkir.",
    "stock_limit": "Jumlah terbanyak yang boleh terjual selama kampanye. Kosongkan bila tanpa batas.",
    "coupon_code": "Opsional. Kode yang ditampilkan ke pembeli.",
    "link_url": "Mis. /#catalog, /cart/, atau alamat lengkap https://…",
    "usage_limit": "Kosongkan bila tanpa batas.",
}
# Same field name, different meaning per section.
SECTION_LABELS = {
    ("categories", "image"): "Gambar kategori",
    ("campaigns", "name"): "Nama kampanye",
    ("shipping", "name"): "Nama yang dilihat pembeli",
}
SECTION_HELP = {
    ("campaigns", "name"): "Hanya untuk Anda, tidak dilihat pembeli.",
    ("shipping", "code"): "Singkatan unik tanpa spasi, mis. kurir-toko.",
    ("shipping", "provider"): "Biarkan “manual” untuk tarif tetap.",
    ("flash-sales", "per_customer_limit"): "Dihitung per nomor HP. Kosongkan bila tanpa batas.",
    ("coupons", "value"): "Rupiah untuk Nominal, angka persen untuk Persentase.",
}
OWN_WORDS = {"categories": {"name"}, "warehouses": None}  # labels the form already words itself (None: all of them)
MONEY = {"flat_rate", "free_above", "sale_price", "minimum_spend"}
WIDE = {"address", "body", "merchant_reply", "seo_description", "message"}
CHOICES = {"text_alignment": {"left": "Kiri", "center": "Tengah", "right": "Kanan"}}


def page(section, title):
    kicker, noun, intro = PAGES.get(section, ("Pengaturan", title.lower(), ""))
    return {"kicker": kicker, "noun": noun, "intro": intro}


def word(form, section):
    """Put the Indonesian wording on a section's form, money boxes as rupiah and moments as a date-time picker."""
    own = OWN_WORDS.get(section, set())
    for name, field in form.fields.items():
        if own is not None and name not in own:
            field.label = SECTION_LABELS.get((section, name)) or (
                field.label if section == "reviews" else LABELS.get(name, field.label))
            field.help_text = SECTION_HELP.get((section, name)) or HELP.get(name) or field.help_text
        if name in CHOICES:
            field.choices = [(key, CHOICES[name].get(key, text)) for key, text in field.choices]
        if name in MONEY:
            field.widget.input_type = "text"
            field.widget.attrs.update({"data-rupiah": "", "inputmode": "numeric"})
        if isinstance(field, forms.DateTimeField):
            field.widget = forms.DateTimeInput(format="%Y-%m-%dT%H:%M",
                attrs={"type": "datetime-local", "class": "control"})
        field.widget.is_wide = name in WIDE
        field.widget.is_check = isinstance(field.widget, forms.CheckboxInput)
    return form
