import uuid

from django.contrib.auth.models import User
from django.core.validators import (
    FileExtensionValidator,
    MaxValueValidator,
    RegexValidator,
)
from django.db import models

from .uploads import StoreUploadPath


class Organization(models.Model):
    name = models.CharField(max_length=160)
    slug = models.SlugField(unique=True)
    owner = models.ForeignKey(User, on_delete=models.PROTECT, related_name="organizations")
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.name


hex_color = RegexValidator(r"^#[0-9a-fA-F]{6}$", "Gunakan warna heksadesimal, misalnya #f97316.")


class Store(models.Model):
    THEME_CHOICES = [("modern", "Modern"), ("warm", "Warm")]
    FONT_CHOICES = [("sans", "Sans modern"), ("serif", "Serif elegan"), ("rounded", "Rounded ramah")]
    FONT_STACKS = {
        "sans": "Inter,ui-sans-serif,system-ui,sans-serif",
        "serif": "ui-serif,Georgia,Cambria,'Times New Roman',serif",
        "rounded": "ui-rounded,'SF Pro Rounded','Nunito','Segoe UI',system-ui,sans-serif",
    }
    LOGO_SIZES = [("small", "Kecil"), ("medium", "Sedang"), ("large", "Besar")]
    COVER_LAYOUTS = [("split", "Teks + panel info"), ("image", "Foto latar penuh"),
        ("centered", "Teks di tengah")]
    owner = models.ForeignKey(User, on_delete=models.PROTECT, related_name="stores")
    # Free trial of the back office: after this moment the company can open nothing but a "contact sales"
    # notice. Empty means full access (every company installed before trials, and every paying one).
    trial_ends_at = models.DateTimeField(null=True, blank=True, db_index=True)
    organization = models.ForeignKey(Organization, on_delete=models.PROTECT, related_name="stores",
        null=True, blank=True)
    # The reseller partner who sells and looks after this company (Konsol partner, ``resellers.py``); empty = the
    # platform's own client.
    reseller = models.ForeignKey("shops.ResellerPartner", on_delete=models.SET_NULL, related_name="clients",
        null=True, blank=True)
    # A sample company a partner shows on a sales call (``demo_company.build``): kept out of revenue, renewals and
    # onboarding counts, and marked "Perusahaan demo" in the back office.
    is_demo = models.BooleanField(default=False)
    name = models.CharField(max_length=120)
    logo = models.FileField(upload_to=StoreUploadPath("branding"), blank=True,
        validators=[FileExtensionValidator(["png", "jpg", "jpeg", "webp"])],
        help_text="Logo PNG, JPG, or WebP. Recommended square or horizontal, maximum 5 MB.")
    logo_size = models.CharField(max_length=10, choices=LOGO_SIZES, default="medium")
    allow_negative_stock = models.BooleanField(default=False, verbose_name="Izinkan stok minus",
        help_text="Admin dan manajer boleh menjual melebihi stok tercatat. Kekurangannya dicatat sebagai "
            "stok minus dengan harga pokok sementara, lalu dikoreksi saat barang diterima.")
    # Invoices are final once issued (``tax/invoice_rules.py``): lines, amounts, date and the buyer's tax identity no
    # longer change; a mistake is corrected by a credit note or by cancelling and issuing again. Off in the model so
    # older tests keep their editable invoices; every installed company has it on (``provisioning.install``, migration).
    lock_issued_invoices = models.BooleanField(default=False, verbose_name="Kunci invoice setelah terbit")
    # Owner, admin, manager and finance must sign in with a second step (apps/shops/two_factor.py); checked at sign-in.
    require_two_factor = models.BooleanField(default=False, verbose_name="Wajibkan verifikasi dua langkah")
    # How many days before today an invoice may be dated by someone without ``sales.backdate``; empty = no limit
    # (model default, so older tests stay as they were; 7 for every installed company).
    invoice_backdate_days = models.PositiveSmallIntegerField(null=True, blank=True)
    # How the company sells, asked once on Mulai di sini (``start_guide.WAYS``: marketplace, toko, grosir, mitra,
    # langsung); the guide shows the steps those ways need. Empty = not asked yet (every step shown).
    selling_ways = models.JSONField(default=list, blank=True)
    show_store_name = models.BooleanField(default=True,
        help_text="Matikan jika logo sudah memuat nama toko.")
    # The most an invoice may be discounted (line discounts + invoice discount, % of the lines before discount) by
    # someone without ``sales.discount_override``; empty = no limit (``tax/discount_limit.py``).
    max_invoice_discount_pct = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    slug = models.SlugField(unique=True)
    domain = models.CharField(max_length=253, unique=True, null=True, blank=True)
    database_alias = models.SlugField(default="default", help_text="Deployment database alias; credentials remain in environment configuration.")
    description = models.TextField(blank=True)
    theme = models.CharField(max_length=30, choices=THEME_CHOICES, default="modern")
    storefront_template = models.CharField(max_length=30, blank=True,
        help_text="Preset tampilan terakhir yang diterapkan.")
    primary_color = models.CharField(max_length=7, default="#f97316", validators=[hex_color])
    background_color = models.CharField(max_length=7, default="#fffaf5", validators=[hex_color])
    font_family = models.CharField(max_length=10, choices=FONT_CHOICES, default="sans")
    cover_layout = models.CharField(max_length=10, choices=COVER_LAYOUTS, default="split")
    cover_image = models.FileField(upload_to=StoreUploadPath("branding"), blank=True,
        validators=[FileExtensionValidator(["png", "jpg", "jpeg", "webp"])],
        help_text="Foto sampul beranda. Disarankan 1920 × 900 px, maksimal 5 MB.")
    cover_overlay = models.PositiveSmallIntegerField(default=45, validators=[MaxValueValidator(90)],
        help_text="Kegelapan lapisan di atas foto sampul (0–90%) agar teks tetap terbaca.")
    hero_eyebrow = models.CharField(max_length=100, blank=True)
    hero_title = models.CharField(max_length=180, blank=True)
    hero_text = models.TextField(blank=True)
    hero_button_label = models.CharField(max_length=40, blank=True)
    catalog_eyebrow = models.CharField(max_length=40, blank=True)
    catalog_title = models.CharField(max_length=100, blank=True)
    trust_title_1 = models.CharField(max_length=80, blank=True)
    trust_text_1 = models.CharField(max_length=120, blank=True)
    trust_title_2 = models.CharField(max_length=80, blank=True)
    trust_text_2 = models.CharField(max_length=120, blank=True)
    trust_title_3 = models.CharField(max_length=80, blank=True)
    trust_text_3 = models.CharField(max_length=120, blank=True)
    announcement_text = models.CharField(max_length=160, blank=True)
    announcement_link_label = models.CharField(max_length=40, blank=True)
    announcement_link_url = models.CharField(max_length=300, blank=True)
    campaign_eyebrow = models.CharField(max_length=80, blank=True)
    campaign_title = models.CharField(max_length=160, blank=True)
    campaign_text = models.CharField(max_length=280, blank=True)
    campaign_button_label = models.CharField(max_length=40, blank=True)
    campaign_link_url = models.CharField(max_length=300, blank=True)
    # The book currency (apps/shops/currency.py): every amount follows it; fixed once the books have an entry.
    currency = models.CharField(max_length=3, default="IDR", choices=[("IDR", "Rupiah (IDR)"),
        ("USD", "Dolar AS (USD)"), ("EUR", "Euro (EUR)")])
    tax_rate = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    support_phone = models.CharField(max_length=30, blank=True)
    support_email = models.EmailField(blank=True)
    instagram = models.CharField(max_length=30, blank=True,
        help_text="Nama pengguna Instagram toko, tanpa @. Tampil sebagai ikon di toko.")
    terms_url = models.URLField(blank=True)
    privacy_url = models.URLField(blank=True)
    return_policy = models.TextField(blank=True)
    loyalty_enabled = models.BooleanField(default=False)
    loyalty_points_per_step = models.PositiveIntegerField(default=1,
        help_text="Points earned for each completed spending step.")
    loyalty_spend_step = models.PositiveIntegerField(default=10000,
        help_text="IDR spend required to earn points.")
    loyalty_point_value = models.PositiveIntegerField(default=100,
        help_text="IDR discount value of one point.")
    loyalty_min_redeem = models.PositiveIntegerField(default=10)
    listed_in_directory = models.BooleanField(default=True,
        help_text="Tampilkan toko ini di direktori toko platform.")
    is_active = models.BooleanField(default=True)
    # Months after which buyers' contacts on old orders are cleared (``buyer_privacy.py``); empty: never.
    buyer_retention_months = models.PositiveSmallIntegerField(null=True, blank=True)
    is_open = models.BooleanField(default=True,
        help_text="Toko aktif buka. Matikan untuk menampilkan halaman 'toko sedang tutup' di storefront.")
    verified_at = models.DateTimeField(null=True, blank=True,
        help_text="Diisi tim Lakuin setelah identitas usaha dicek (KTP/NIB). Menampilkan lencana "
            "Terverifikasi di toko.")
    created_at = models.DateTimeField(auto_now_add=True)

    # Marketing pixels and analytics, loaded on the storefront only after the shopper accepts
    # cookies. IDs only (validated), never pasted scripts.
    ga4_id = models.CharField("Google Analytics 4", max_length=20, blank=True)
    gtm_id = models.CharField("Google Tag Manager", max_length=20, blank=True)
    google_ads_id = models.CharField("Google Ads", max_length=20, blank=True)
    meta_pixel_id = models.CharField("Meta Pixel", max_length=20, blank=True)
    tiktok_pixel_id = models.CharField("TikTok Pixel", max_length=30, blank=True)
    clarity_id = models.CharField("Microsoft Clarity", max_length=20, blank=True)
    google_site_verification = models.CharField("Google Search Console", max_length=100,
        blank=True)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=models.Q(loyalty_points_per_step__gt=0),
                name="store_loyalty_earn_positive"),
            models.CheckConstraint(condition=models.Q(loyalty_spend_step__gt=0),
                name="store_loyalty_step_positive"),
            models.CheckConstraint(condition=models.Q(loyalty_point_value__gt=0),
                name="store_loyalty_value_positive"),
        ]

    def __str__(self): return self.name

    @property
    def whatsapp_url(self):
        """wa.me chat link for the store's support number (Indonesian 08… becomes 628…)."""
        digits = "".join(character for character in self.support_phone if character.isdigit())
        if digits.startswith("0"):
            digits = "62" + digits[1:]
        return f"https://wa.me/{digits}" if len(digits) >= 9 else ""

    @property
    def instagram_url(self):
        return f"https://www.instagram.com/{self.instagram}/" if self.instagram else ""

    @property
    def font_stack(self):
        return self.FONT_STACKS.get(self.font_family, self.FONT_STACKS["sans"])



class MarketingCampaign(models.Model):
    store = models.ForeignKey(Store, on_delete=models.CASCADE, related_name="marketing_campaigns")
    name = models.CharField(max_length=120, help_text="Internal campaign name.")
    headline = models.CharField(max_length=160)
    message = models.CharField(max_length=280, blank=True)
    coupon_code = models.CharField(max_length=50, blank=True, help_text="Optional voucher code shown to shoppers.")
    button_label = models.CharField(max_length=40, blank=True)
    link_url = models.CharField(max_length=300, blank=True)
    popup_image = models.FileField(upload_to=StoreUploadPath("campaigns"), blank=True,
        validators=[FileExtensionValidator(["png", "jpg", "jpeg", "webp"])])
    show_countdown = models.BooleanField(default=True)
    show_popup = models.BooleanField(default=False)
    starts_at = models.DateTimeField()
    ends_at = models.DateTimeField()
    position = models.PositiveSmallIntegerField(default=0)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["position", "-starts_at", "id"]

    def __str__(self):
        return self.name


class StorefrontSlide(models.Model):
    ALIGNMENTS = [("left", "Left"), ("center", "Center"), ("right", "Right")]
    store = models.ForeignKey(Store, on_delete=models.CASCADE, related_name="storefront_slides")
    image = models.FileField(upload_to=StoreUploadPath("banners"),
        validators=[FileExtensionValidator(["png", "jpg", "jpeg", "webp"])],
        help_text="Foto landscape, disarankan 1920 × 640 px (rasio 3:1), maksimal 5 MB.")
    mobile_image = models.FileField(upload_to=StoreUploadPath("banners"), blank=True,
        validators=[FileExtensionValidator(["png", "jpg", "jpeg", "webp"])],
        help_text="Opsional: potongan khusus ponsel, landscape 1200 × 600 px (rasio 2:1).")
    eyebrow = models.CharField(max_length=80, blank=True)
    headline = models.CharField(max_length=180, blank=True)
    subheadline = models.CharField(max_length=280, blank=True)
    button_label = models.CharField(max_length=40, blank=True)
    link_url = models.CharField(max_length=300, blank=True,
        help_text="Use /#catalog, /cart/, or a complete https:// URL.")
    text_alignment = models.CharField(max_length=10, choices=ALIGNMENTS, default="left")
    position = models.PositiveSmallIntegerField(default=0)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["position", "id"]

    def __str__(self):
        return self.headline or f"Slide {self.position + 1}"


class StoreStaff(models.Model):
    store = models.ForeignKey(Store, on_delete=models.CASCADE, related_name="staff_members")
    user = models.ForeignKey(User, on_delete=models.CASCADE)
    role = models.CharField(max_length=20, choices=[("admin", "Group/Brand Admin"),
        ("manager", "Brand Manager"), ("warehouse", "Warehouse"), ("finance", "Finance"),
        ("customer_service", "Customer Service"), ("ops", "Operations"), ("viewer", "Viewer"),
        ("bookkeeper", "Akuntan"), ("ar_staff", "Staf Piutang (AR)"), ("ap_staff", "Staf Utang (AP)"),
        ("tax_staff", "Staf Pajak"), ("cashier", "Kasir"), ("accountant", "Auditor (hanya lihat)")])
    # A cashier is pinned to one outlet: the register screen shows that outlet's registers only. Back-office
    # roles leave it empty and see every outlet.
    outlet = models.ForeignKey("catalog.Warehouse", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="pinned_staff", verbose_name="Outlet",
        help_text="Kasir hanya melayani register di outlet ini.")
    # Lokasi (site) access, see ``shops/sites.py``: empty means every location of the company (the default, so
    # nobody loses access); otherwise this person sees and changes only these warehouses and outlets.
    sites = models.ManyToManyField("catalog.Warehouse", blank=True, related_name="site_staff",
        verbose_name="Lokasi", help_text="Kosong = semua lokasi.")
    # Menu pribadi, see ``shops/staff_menus.py``: the sidebar links (``merchant_nav.link_key``) this person sees, chosen
    # by the owner within what the role allows. Empty = every menu of the role.
    menu = models.JSONField(default=list, blank=True)
    class Meta:
        constraints = [models.UniqueConstraint(fields=["store", "user"], name="unique_store_staff")]


class Customer(models.Model):
    STATUS_PENDING = "pending"
    STATUS_ACTIVE = "active"
    STATUS_BLOCKED = "blocked"
    STATUS_CHOICES = [
        (STATUS_PENDING, "Menunggu Konfirmasi"),
        (STATUS_ACTIVE, "Aktif"),
        (STATUS_BLOCKED, "Diblokir"),
    ]
    SOURCE_MANUAL, SOURCE_IMPORT, SOURCE_INVOICE = "manual", "import", "invoice"
    SOURCE_SALES_IMPORT, SOURCE_MARKETPLACE, SOURCE_ORDER = "sales_import", "marketplace", "order"
    SOURCE_POS, SOURCE_OPENING = "pos", "opening"
    SOURCE_CHOICES = [
        (SOURCE_MANUAL, "Ditambah manual"),
        (SOURCE_IMPORT, "Impor pelanggan"),
        (SOURCE_INVOICE, "Formulir invoice"),
        (SOURCE_SALES_IMPORT, "Impor penjualan"),
        (SOURCE_MARKETPLACE, "Marketplace"),
        (SOURCE_ORDER, "Pesanan"),
        (SOURCE_POS, "Kasir"),
        (SOURCE_OPENING, "Saldo awal"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    store = models.ForeignKey(Store, on_delete=models.CASCADE, related_name="customers")
    name = models.CharField(max_length=120)
    email = models.EmailField(blank=True)
    phone = models.CharField(max_length=30, blank=True)
    # Human-readable customer code: auto-assigned on creation or imported from marketplace
    customer_code = models.CharField(
        max_length=80, blank=True, db_index=True,
        help_text="ID pelanggan dari Shopee, Tokopedia, atau input manual.")
    accepts_marketing = models.BooleanField(default=False)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=STATUS_ACTIVE, db_index=True)
    # Company / B2B fields — blank for individual customers
    company_name = models.CharField(max_length=160, blank=True,
        help_text="Nama perusahaan untuk pelanggan B2B.")
    npwp = models.CharField(max_length=20, blank=True,
        help_text="NPWP wajib pajak, dicetak di invoice.")
    address = models.TextField(blank=True,
        help_text="Alamat tagihan / pengiriman default.")
    # Source channel buyer (set for marketplace-imported customers)
    channel_buyer = models.OneToOneField(
        "channels.ChannelBuyer", on_delete=models.SET_NULL,
        null=True, blank=True, related_name="customer")
    # Seller's labels, comma separated, e.g. "reseller, vip". Used by segments.
    tags = models.CharField(max_length=300, blank=True)
    # Selling terms: the invoice form fills the due date and prices the lines from these.
    payment_terms_days = models.PositiveSmallIntegerField(null=True, blank=True,
        help_text="Termin pembayaran (hari) untuk invoice kredit. Kosong: ditanyakan setiap kali.")
    # Syarat bayar cepat "2/10": the invoice form starts on these; the invoice keeps its own copy (tax/early_pay.py).
    early_pay_percent = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    early_pay_days = models.PositiveSmallIntegerField(null=True, blank=True)
    salesperson = models.ForeignKey("tax.Salesperson", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="customers")   # Penjual the invoice form starts on
    price_list = models.ForeignKey("catalog.PriceList", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="customers", help_text="Daftar harga yang dipakai untuk pelanggan ini.")
    credit_limit = models.DecimalField(max_digits=16, decimal_places=2, null=True, blank=True,
        help_text="Batas piutang untuk invoice kredit. Kosong: tanpa batas; 0: hanya tunai.")
    # The key of this customer's own order page (``/p/<token>/``, tax/order_link.py); empty: no page.
    order_token = models.CharField(max_length=40, blank=True, default="", db_index=True)
    # Where this customer came from, written once by whatever made it (customer_source.py). Empty: made before
    # 2026-12-29, when this was not recorded. The note is the file name or the marketplace store.
    source = models.CharField(max_length=20, choices=SOURCE_CHOICES, blank=True, default="")
    source_note = models.CharField(max_length=160, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["store", "phone"],
                condition=models.Q(phone__gt=""),
                name="unique_store_customer_phone",
            ),
            models.UniqueConstraint(
                fields=["store", "customer_code"],
                condition=models.Q(customer_code__gt=""),
                name="unique_store_customer_code",
            ),
        ]

    def save(self, *args, **kwargs):
        if not self.customer_code:
            # Set customer_code from channel_buyer external_id or generate one
            if self.channel_buyer_id:
                from apps.channels.models import ChannelBuyer
                try:
                    cb = ChannelBuyer.objects.get(pk=self.channel_buyer_id)
                    self.customer_code = f"{cb.platform.upper()}-{cb.external_id[:40]}"
                except ChannelBuyer.DoesNotExist:
                    pass
        super().save(*args, **kwargs)

    @property
    def tag_list(self): return [tag.strip() for tag in self.tags.split(",") if tag.strip()]

    def __str__(self): return self.name


class EmailBroadcast(models.Model):
    """One promotional email to a customer segment, sent in batches by the worker to customers
    who agreed to promotions. Each email carries an unsubscribe link."""
    STATUS = [("queued", "Dalam antrean"), ("sending", "Sedang dikirim"), ("sent", "Terkirim")]
    store = models.ForeignKey(Store, on_delete=models.CASCADE, related_name="email_broadcasts")
    subject = models.CharField(max_length=150)
    body = models.TextField()
    segment = models.JSONField(default=dict)
    segment_label = models.CharField(max_length=300, blank=True)
    status = models.CharField(max_length=10, choices=STATUS, default="queued")
    recipients = models.PositiveIntegerField(default=0)
    sent_count = models.PositiveIntegerField(default=0)
    failed_count = models.PositiveIntegerField(default=0)
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]


class EmailBroadcastRecipient(models.Model):
    broadcast = models.ForeignKey(EmailBroadcast, on_delete=models.CASCADE, related_name="deliveries")
    customer = models.ForeignKey(Customer, on_delete=models.SET_NULL, null=True, blank=True)
    email = models.EmailField()
    sent_at = models.DateTimeField(null=True, blank=True)
    error = models.CharField(max_length=200, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["broadcast", "email"], name="one_email_per_broadcast")]


class AuditImmutable(Exception):
    pass


class AppendOnlyQuerySet(models.QuerySet):
    """A log is append-only: nothing rewrites or removes what was recorded. The only update allowed is Django's own
    bookkeeping when a related row goes: blanking the fields named in the model's ``NULLED_ON_DELETE``
    (``SET_NULL``). A ``CASCADE`` delete (a company removed on Konsol partner, only when it has no books) deletes
    without calling this queryset."""

    def update(self, **kwargs):
        if kwargs and set(kwargs) <= set(self.model.NULLED_ON_DELETE) and all(v is None for v in kwargs.values()):
            return super().update(**kwargs)
        raise AuditImmutable("Riwayat aktivitas tidak boleh diubah.")

    def delete(self):
        raise AuditImmutable("Riwayat aktivitas tidak boleh dihapus.")


class AuditLog(models.Model):
    """What a person did in a company (``shops.audit.log``), shown as each document's history. Append-only."""
    NULLED_ON_DELETE = ("actor",)
    objects = AppendOnlyQuerySet.as_manager()
    store = models.ForeignKey(Store, on_delete=models.CASCADE, related_name="audit_logs")
    actor = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)
    action = models.CharField(max_length=100)
    object_type = models.CharField(max_length=100)
    object_id = models.CharField(max_length=100)
    details = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)

    def save(self, *args, **kwargs):
        if self.pk and not self._state.adding:
            raise AuditImmutable("Riwayat aktivitas tidak boleh diubah.")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise AuditImmutable("Riwayat aktivitas tidak boleh dihapus.")


class StorePage(models.Model):
    """Brand content such as About, FAQ, size guide or shipping info, served at /pages/<slug>/.
    The body is plain text rendered with line breaks, so merchant input can never inject HTML."""
    store = models.ForeignKey(Store, on_delete=models.CASCADE, related_name="pages")
    title = models.CharField(max_length=120)
    slug = models.SlugField(max_length=80)
    body = models.TextField()
    seo_description = models.CharField(max_length=320, blank=True)
    show_in_header = models.BooleanField(default=False)
    show_in_footer = models.BooleanField(default=True)
    position = models.PositiveSmallIntegerField(default=0)
    is_published = models.BooleanField(default=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["position", "id"]
        constraints = [models.UniqueConstraint(fields=["store", "slug"], name="unique_store_page_slug")]

    def __str__(self):
        return self.title


class NewsletterSubscriber(models.Model):
    store = models.ForeignKey(Store, on_delete=models.CASCADE, related_name="newsletter_subscribers")
    email = models.EmailField()
    source = models.CharField(max_length=40, default="footer")
    unsubscribe_token = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    subscribed_at = models.DateTimeField(auto_now_add=True)
    unsubscribed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["store", "email"], name="unique_store_subscriber")]

    def __str__(self):
        return self.email

    @property
    def is_subscribed(self):
        return self.unsubscribed_at is None


class CampaignLink(models.Model):
    """A seller's own marketing short link, lakuin.store/s/<code>, for a bio, a post, an ad or
    a WhatsApp blast. It opens a page of their store and the orders that follow are counted
    for it. Separate from Ajak teman, which invites other sellers to Lakuin."""
    store = models.ForeignKey(Store, on_delete=models.CASCADE, related_name="campaign_links")
    name = models.CharField(max_length=80, help_text="Contoh: Bio Instagram, Promo Lebaran.")
    code = models.SlugField(max_length=40, unique=True)
    destination = models.CharField(max_length=300, default="/",
        help_text="Halaman toko yang dibuka, mis. / atau /products/kaos-polos/.")
    clicks = models.PositiveIntegerField(default=0)
    last_clicked_at = models.DateTimeField(null=True, blank=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self): return f"{self.store} · {self.name}"


class Outlet(models.Model):
    """A physical sales location (branch/cabang) under a Store. Orders, invoices,
    and expenses can be tagged to an outlet for per-branch P&L. Products and
    customers are shared across all outlets in a store."""
    store = models.ForeignKey(Store, on_delete=models.CASCADE, related_name="outlets")
    name = models.CharField(max_length=120)
    address = models.TextField(blank=True)
    phone = models.CharField(max_length=30, blank=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name"]
        constraints = [models.UniqueConstraint(fields=["store", "name"], name="unique_store_outlet_name")]

    def __str__(self):
        return f"{self.name} ({self.store.name})"


class PlatformSettings(models.Model):
    """Platform-wide settings the partner edits on /platform/settings/ (one row, id 1). An empty field falls
    back to the server setting of the same name."""
    sales_whatsapp = models.CharField(max_length=30, blank=True)
    sales_email = models.EmailField(blank=True)
    default_trial_days = models.PositiveSmallIntegerField(null=True, blank=True,
        help_text="Lama uji coba yang diisi otomatis di halaman instalasi. Kosong: tanpa uji coba.")
    # Marketplace partner apps (one per platform, serving every company). Secrets are encrypted; an empty
    # field falls back to the server setting (SHOPEE_PARTNER_ID ...), see channels/partner_keys.py.
    shopee_partner_id = models.CharField(max_length=30, blank=True)
    encrypted_shopee_partner_key = models.TextField(blank=True)
    shopee_live = models.BooleanField(default=False, help_text="Off: Shopee sandbox host; on: production host.")
    tiktok_app_key = models.CharField(max_length=60, blank=True)
    encrypted_tiktok_app_secret = models.TextField(blank=True)
    tiktok_service_id = models.CharField(max_length=60, blank=True)
    # Brick (onebrick.io): the bank-data provider behind "Mutasi otomatis" (``accounting/bank_feeds.py``).
    brick_client_id = models.CharField(max_length=80, blank=True)
    encrypted_brick_client_secret = models.TextField(blank=True)
    brick_live = models.BooleanField(default=False, help_text="Off: Brick sandbox; on: production.")
    # AWS Textract (AnalyzeExpense) for "Baca tagihan otomatis" (``accounting/document_reader.py``). Empty keys:
    # the server's own AWS credentials (the EC2 instance role) are used.
    textract_region = models.CharField(max_length=30, blank=True)
    textract_access_key = models.CharField(max_length=40, blank=True)
    encrypted_textract_secret = models.TextField(blank=True)

    @classmethod
    def get(cls):
        return cls.objects.get_or_create(pk=1)[0]

    @property
    def shopee_partner_key(self):
        from apps.integrations.secrets import decrypt
        return decrypt(self.encrypted_shopee_partner_key)

    @shopee_partner_key.setter
    def shopee_partner_key(self, value):
        from apps.integrations.secrets import encrypt
        self.encrypted_shopee_partner_key = encrypt(value)

    @property
    def textract_secret(self):
        from apps.integrations.secrets import decrypt
        return decrypt(self.encrypted_textract_secret)

    @textract_secret.setter
    def textract_secret(self, value):
        from apps.integrations.secrets import encrypt
        self.encrypted_textract_secret = encrypt(value)

    @property
    def brick_client_secret(self):
        from apps.integrations.secrets import decrypt
        return decrypt(self.encrypted_brick_client_secret)

    @brick_client_secret.setter
    def brick_client_secret(self, value):
        from apps.integrations.secrets import encrypt
        self.encrypted_brick_client_secret = encrypt(value)

    @property
    def tiktok_app_secret(self):
        from apps.integrations.secrets import decrypt
        return decrypt(self.encrypted_tiktok_app_secret)

    @tiktok_app_secret.setter
    def tiktok_app_secret(self, value):
        from apps.integrations.secrets import encrypt
        self.encrypted_tiktok_app_secret = encrypt(value)


class PlatformLog(models.Model):
    """What the partner changed on the platform, and from what to what: plans and prices, companies, trials,
    subscriptions, users, platform settings. Rows are only ever added (``AppendOnlyQuerySet``)."""
    NULLED_ON_DELETE = ("actor", "store")
    objects = AppendOnlyQuerySet.as_manager()
    actor = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    actor_name = models.CharField(max_length=150, blank=True)
    action = models.CharField(max_length=60, db_index=True)
    target_type = models.CharField(max_length=40)
    target_label = models.CharField(max_length=200)
    store = models.ForeignKey(Store, on_delete=models.SET_NULL, null=True, blank=True, related_name="platform_logs")
    changes = models.JSONField(default=dict, blank=True)   # {"field": [old, new]}
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at", "-id"]

    def save(self, *args, **kwargs):
        if self.pk and not self._state.adding:
            raise AuditImmutable("Riwayat platform tidak boleh diubah.")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise AuditImmutable("Riwayat platform tidak boleh dihapus.")


class TwoFactor(models.Model):
    """A person's second sign-in step (2026-12-18): a TOTP key for an authenticator app (Google Authenticator,
    Microsoft Authenticator, Authy…), kept encrypted, and one-time recovery codes kept as SHA-256 hashes. A row
    without ``confirmed_at`` is a key being set up and does not count."""
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name="two_factor")
    secret = models.TextField()                                  # encrypted (apps.integrations.secrets)
    confirmed_at = models.DateTimeField(null=True, blank=True)
    last_step = models.BigIntegerField(default=0)                # the newest 30-second step used: never twice
    recovery_codes = models.JSONField(default=list)              # sha256 hex of each unused code
    # Filled: the code goes to this confirmed address instead of an app. Kept apart from User.email, so changing the
    # contact address never moves the second step.
    email = models.EmailField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    @property
    def active(self):
        return self.confirmed_at is not None


class SignInEvent(models.Model):
    """Every sign-in and failed attempt, for the person's own Keamanan akun page."""
    PASSWORD, CODE, RECOVERY, FAILED, CODE_FAILED, EMAIL = ("password", "code", "recovery", "failed", "code_failed",
        "email")
    KINDS = [(PASSWORD, "Masuk"), (CODE, "Masuk dengan kode"), (RECOVERY, "Masuk dengan kode pemulihan"),
        (FAILED, "Kata sandi salah"), (CODE_FAILED, "Kode salah"), (EMAIL, "Masuk dengan kode email")]
    user = models.ForeignKey(User, null=True, blank=True, on_delete=models.CASCADE, related_name="sign_ins")
    username = models.CharField(max_length=150, blank=True)
    kind = models.CharField(max_length=12, choices=KINDS)
    at = models.DateTimeField(auto_now_add=True, db_index=True)
    ip = models.CharField(max_length=64, blank=True)
    host = models.CharField(max_length=120, blank=True)
    user_agent = models.CharField(max_length=300, blank=True)

    class Meta:
        indexes = [models.Index(fields=["user", "-at"])]


class ErrorReport(models.Model):
    """A server error seen on the platform (2026-12-19, user: "what else is needed for this software as a
    service", alerts first): one row per kind of error (``fingerprint``: logger, exception type and the place in our
    code), counted each time it happens again. Filled by ``config.error_log.ErrorReportHandler`` for every ERROR
    log (an unhandled page error, a worker task that failed), shown on Konsol partner › Galat sistem and emailed to
    the partner by ``error_watch.send_alerts``. No request body or form data is kept."""
    fingerprint = models.CharField(max_length=40, unique=True)
    kind = models.CharField(max_length=20, default="log")       # request / worker / log
    title = models.CharField(max_length=300)
    logger = models.CharField(max_length=120, blank=True)
    location = models.CharField(max_length=300, blank=True)    # file:line in our code, innermost
    count = models.PositiveIntegerField(default=1)
    first_seen = models.DateTimeField()
    last_seen = models.DateTimeField(db_index=True)
    last_path = models.CharField(max_length=300, blank=True)
    last_method = models.CharField(max_length=10, blank=True)
    last_user_id = models.IntegerField(null=True, blank=True)
    last_host = models.CharField(max_length=120, blank=True)
    request_id = models.CharField(max_length=64, blank=True)
    traceback = models.TextField(blank=True)
    resolved_at = models.DateTimeField(null=True, blank=True)
    alerted_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-last_seen"]


class ResellerPartner(models.Model):
    """A reseller partner (2026-12-20, user: "I want to do the partner program", reseller partners): sells the
    system, installs and looks after its own clients from the Konsol partner, which shows its members only those
    clients, and earns ``commission_pct`` of what its clients pay for their subscription (``resellers.py``)."""
    name = models.CharField(max_length=120)
    code = models.SlugField(max_length=40, unique=True)
    contact_name = models.CharField(max_length=120, blank=True)
    email = models.EmailField(blank=True)
    phone = models.CharField(max_length=40, blank=True)
    commission_pct = models.DecimalField(max_digits=5, decimal_places=2, default=20)
    bank_account = models.CharField(max_length=200, blank=True, help_text="Where commission is paid.")
    notes = models.TextField(blank=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name


class ResellerMember(models.Model):
    """A person working for a reseller partner: signs in to the Konsol partner for that partner's clients only."""
    partner = models.ForeignKey(ResellerPartner, on_delete=models.CASCADE, related_name="members")
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name="reseller_member")
    created_at = models.DateTimeField(auto_now_add=True)


class ResellerPayout(models.Model):
    """Commission paid to a partner for one month of its clients' paid subscription bills."""
    partner = models.ForeignKey(ResellerPartner, on_delete=models.PROTECT, related_name="payouts")
    month = models.DateField(help_text="First day of the month the commission was earned in.")
    earned = models.DecimalField(max_digits=14, decimal_places=0)
    amount = models.DecimalField(max_digits=14, decimal_places=0)
    reference = models.CharField(max_length=120)
    paid_on = models.DateField()
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-month"]
        constraints = [models.UniqueConstraint(fields=["partner", "month"], name="one_payout_per_partner_month")]


class PrintLayout(models.Model):
    """How one kind of print looks: a product label, a shipping label or the cashier's receipt. ``options`` is
    checked and completed by ``shops/print_layouts.py``, the only place that reads or writes it."""
    KINDS = [("label", "Label produk"), ("shipping", "Label pengiriman"), ("receipt", "Struk kasir")]
    store = models.ForeignKey(Store, on_delete=models.CASCADE, related_name="print_layouts")
    kind = models.CharField(max_length=10, choices=KINDS)
    name = models.CharField(max_length=60)
    options = models.JSONField(default=dict)
    is_default = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["kind", "-is_default", "name"]
        constraints = [
            models.UniqueConstraint(fields=["store", "kind", "name"], name="unique_print_layout_name"),
            models.UniqueConstraint(fields=["store", "kind"], condition=models.Q(is_default=True),
                name="one_default_print_layout_per_kind")]

    def __str__(self):
        return self.name
