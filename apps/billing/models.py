import uuid

from django.db import models

from apps.shops.models import AppendOnlyQuerySet, Store


class Plan(models.Model):
    """A seller subscription tier. Prices are IDR; a null limit means unlimited."""
    code = models.SlugField(unique=True)
    name = models.CharField(max_length=60)
    tagline = models.CharField(max_length=160, blank=True)
    price_monthly = models.DecimalField(max_digits=12, decimal_places=0, default=0)
    price_yearly = models.DecimalField(max_digits=12, decimal_places=0, default=0)
    # The slashed ("harga coret") price shown struck through next to the price actually charged above. 0 means no
    # discount is shown. The discount percentage is worked out from the two, never typed.
    list_price_monthly = models.DecimalField(max_digits=12, decimal_places=0, default=0,
        help_text="Harga normal per bulan (dicoret). 0 = tanpa diskon.")
    list_price_yearly = models.DecimalField(max_digits=12, decimal_places=0, default=0,
        help_text="Harga normal per tahun (dicoret). 0 = tanpa diskon.")
    max_products = models.PositiveIntegerField(null=True, blank=True,
        help_text="Produk aktif maksimal. Kosongkan untuk tanpa batas.")
    allow_custom_domain = models.BooleanField(default=False)
    included_outlets = models.PositiveIntegerField(null=True, blank=True, default=1,
        help_text="Outlet yang sudah termasuk harga paket. Kosongkan untuk tanpa batas.")
    extra_outlet_price = models.DecimalField(max_digits=12, decimal_places=0, null=True,
        blank=True, help_text="Harga per outlet tambahan per bulan. Kosong: tidak bisa menambah "
            "outlet (perlu upgrade).")
    max_channels = models.PositiveIntegerField(null=True, blank=True,
        help_text="Toko marketplace yang dapat dihubungkan. Kosongkan untuk tanpa batas.")
    allow_payout_reconciliation = models.BooleanField(default=False,
        help_text="Catat dan cocokkan pencairan dana gateway & marketplace.")
    full_books = models.BooleanField(default=True, verbose_name="Akuntansi lengkap",
        help_text="Pembelian, kas & bank, buku besar, laporan keuangan, pajak, mitra dan kasir. Tanpa ini "
            "paket hanya untuk marketplace: pesanan, invoice, produk, stok dan pelanggan.")
    contact_sales = models.BooleanField(default=False,
        help_text="Paket khusus: penjual menghubungi tim sales, tidak bisa dibeli sendiri. "
            "Pengelola platform menetapkannya ke toko lewat admin.")
    features = models.TextField(blank=True, help_text="Satu keunggulan per baris, tampil di "
        "halaman harga.")
    is_default = models.BooleanField(default=False,
        help_text="Paket untuk toko baru dan toko yang langganannya berakhir.")
    is_public = models.BooleanField(default=True)
    sort_order = models.PositiveSmallIntegerField(default=0)
    document_credits_monthly = models.PositiveIntegerField(default=0, verbose_name="Kredit baca dokumen per bulan",
        help_text="Halaman tagihan/nota yang boleh dibaca otomatis (OCR) tiap bulan. 0: hanya dengan kredit yang dibeli.")

    class Meta:
        ordering = ["sort_order", "price_monthly"]
        constraints = [
            models.UniqueConstraint(fields=["is_default"], condition=models.Q(is_default=True),
                name="single_default_plan"),
            models.CheckConstraint(condition=models.Q(price_monthly__gte=0, price_yearly__gte=0),
                name="plan_price_non_negative"),
        ]

    def __str__(self): return self.name

    @property
    def is_paid(self): return self.price_monthly > 0

    @staticmethod
    def _discount_pct(list_price, price):
        """Whole-number percent off the slashed price, 0 when there is no real discount."""
        if not list_price or list_price <= price:
            return 0
        from decimal import ROUND_HALF_UP, Decimal
        return int(((list_price - price) / list_price * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP))

    @property
    def discount_pct_monthly(self): return self._discount_pct(self.list_price_monthly, self.price_monthly)

    @property
    def discount_pct_yearly(self): return self._discount_pct(self.list_price_yearly, self.price_yearly)

    @property
    def feature_list(self): return [line.strip() for line in self.features.splitlines() if line.strip()]

    def price_for(self, months):
        return self.price_yearly if months == 12 else self.price_monthly


class Subscription(models.Model):
    """A store's plan. Stores without one were created by the platform operator and are
    not limited; every self-serve store gets one at signup."""
    store = models.OneToOneField(Store, on_delete=models.CASCADE, related_name="subscription")
    plan = models.ForeignKey(Plan, on_delete=models.PROTECT, related_name="subscriptions")
    current_period_end = models.DateTimeField(null=True, blank=True,
        help_text="Akhir masa aktif paket berbayar. Kosong untuk paket gratis.")
    # Before each period ends Lakuin bills the next one and reminds the seller to pay it.
    auto_renew = models.BooleanField(default=True)
    # Outlets bought on top of those the plan includes; renewals bill them too.
    extra_outlets = models.PositiveIntegerField(default=0)
    renew_months = models.PositiveSmallIntegerField(default=1, choices=[(1, "Bulanan"),
        (12, "Tahunan")])
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self): return f"{self.store} · {self.plan}"


class SubscriptionInvoice(models.Model):
    STATUS = [("pending", "Menunggu pembayaran"), ("paid", "Lunas"), ("failed", "Gagal"),
        ("cancelled", "Dibatalkan")]
    PERIODS = [(1, "1 bulan"), (12, "12 bulan")]
    KINDS = [("checkout", "Dibeli dari menu Langganan"), ("renewal", "Perpanjangan otomatis"),
        ("outlets", "Tambah outlet"), ("manual", "Dicatat partner")]
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    kind = models.CharField(max_length=10, choices=KINDS, default="checkout")
    # Renewals: the period end they continue from, and how many reminders went out.
    due_at = models.DateTimeField(null=True, blank=True)
    reminders_sent = models.PositiveSmallIntegerField(default=0)
    # Extra outlets this invoice pays for: all of them for a period, or those being added.
    extra_outlets = models.PositiveIntegerField(default=0)
    store = models.ForeignKey(Store, on_delete=models.CASCADE, related_name="subscription_invoices")
    plan = models.ForeignKey(Plan, on_delete=models.PROTECT)
    months = models.PositiveSmallIntegerField(choices=PERIODS, default=1)
    amount = models.DecimalField(max_digits=12, decimal_places=0)
    # Referral discount already taken off `amount` (the price before it is amount + discount).
    discount = models.DecimalField(max_digits=12, decimal_places=0, default=0)
    status = models.CharField(max_length=20, choices=STATUS, default="pending")
    provider = models.CharField(max_length=40)
    payment_reference = models.CharField(max_length=80, blank=True, db_index=True)
    checkout_url = models.URLField(max_length=500, blank=True)
    period_start = models.DateTimeField(null=True, blank=True)
    period_end = models.DateTimeField(null=True, blank=True)
    paid_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [models.CheckConstraint(condition=models.Q(amount__gt=0),
            name="subscription_invoice_amount_positive"),
            models.UniqueConstraint(fields=["store", "due_at"],
                condition=models.Q(kind="renewal"), name="one_renewal_per_period")]

    def __str__(self): return f"{self.store} · {self.plan} · {self.get_status_display()}"


class SubscriptionCheckout(models.Model):
    """One payment page opened for an invoice. A DOKU page expires within the hour, so a renewal
    invoice can get several; every reference is kept so a late payment on an older page is
    still matched to its invoice."""
    invoice = models.ForeignKey(SubscriptionInvoice, on_delete=models.CASCADE,
        related_name="checkouts")
    reference = models.CharField(max_length=80, unique=True)
    checkout_url = models.URLField(max_length=500, blank=True)
    # "checkout" = DOKU's own page; "va_<bank>" = a virtual account shown on our payment page.
    method = models.CharField(max_length=20, default="checkout")
    pay_code = models.CharField(max_length=40, blank=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    instructions_url = models.URLField(max_length=500, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)


class Referral(models.Model):
    """A store that opened through another store's invite link (lakuin.store/start/?ref=slug).
    It qualifies, and rewards the inviting store, once the new store pays its first plan."""
    STATUS = [("signed_up", "Sudah daftar"), ("qualified", "Sudah berlangganan"),
        ("rejected", "Tidak memenuhi syarat")]
    referrer = models.ForeignKey(Store, on_delete=models.CASCADE, related_name="referrals_made")
    referred = models.OneToOneField(Store, on_delete=models.CASCADE, related_name="referred_by")
    status = models.CharField(max_length=20, choices=STATUS, default="signed_up")
    note = models.CharField(max_length=160, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    qualified_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self): return f"{self.referrer} → {self.referred}"


class ReferralReward(models.Model):
    """One discounted month: `percent` off one month of the plan, taken off a subscription
    invoice. Held by a pending invoice, spent when that invoice is paid, and free again when
    the invoice fails or is cancelled."""
    KINDS = [("welcome", "Diskon pendaftaran lewat undangan"),
        ("referrer", "Hadiah mengajak toko lain")]
    store = models.ForeignKey(Store, on_delete=models.CASCADE, related_name="referral_rewards")
    referral = models.ForeignKey(Referral, on_delete=models.CASCADE, related_name="rewards")
    kind = models.CharField(max_length=10, choices=KINDS)
    percent = models.PositiveSmallIntegerField()
    invoice = models.ForeignKey(SubscriptionInvoice, on_delete=models.SET_NULL, null=True,
        blank=True, related_name="referral_rewards")
    used_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at", "id"]
        constraints = [models.UniqueConstraint(fields=["referral", "kind"],
            name="one_reward_per_referral_side")]

    def __str__(self): return f"{self.store} · {self.percent}% · {self.get_kind_display()}"


class ReferralLink(models.Model):
    """Visits to a store's Ajak teman short link, lakuin.store/r/<slug>."""
    store = models.OneToOneField(Store, on_delete=models.CASCADE, related_name="referral_link")
    clicks = models.PositiveIntegerField(default=0)
    last_clicked_at = models.DateTimeField(null=True, blank=True)

    def __str__(self): return f"{self.store} · {self.clicks} klik"


class CreditEntry(models.Model):
    """One movement of a company's document-reading credits (``billing/credits.py``): the plan's monthly
    allowance, a pack the partner sold, a grant, a page read, a refund for a failed read, or monthly credits
    that lapsed. The balance is the sum. Append-only: a mistake is a new entry."""
    KINDS = [("monthly", "Kuota bulanan paket"), ("purchase", "Pembelian kredit"), ("grant", "Bonus dari partner"),
        ("use", "Dipakai membaca dokumen"), ("refund", "Dikembalikan (gagal dibaca)"),
        ("expire", "Kuota bulanan hangus")]
    NULLED_ON_DELETE = ("actor",)
    objects = AppendOnlyQuerySet.as_manager()
    store = models.ForeignKey(Store, on_delete=models.CASCADE, related_name="credit_entries")
    kind = models.CharField(max_length=10, choices=KINDS)
    amount = models.IntegerField(help_text="Positif menambah, negatif memakai.")
    reference = models.CharField(max_length=80, blank=True)
    note = models.CharField(max_length=200, blank=True)
    actor = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        constraints = [models.UniqueConstraint(fields=["store", "kind", "reference"],
            condition=models.Q(kind__in=["monthly", "expire"]), name="one_monthly_credit_per_month")]

    def save(self, *args, **kwargs):
        from apps.shops.models import AuditImmutable
        if self.pk and not self._state.adding:
            raise AuditImmutable("Riwayat kredit tidak boleh diubah.")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        from apps.shops.models import AuditImmutable
        raise AuditImmutable("Riwayat kredit tidak boleh dihapus.")
