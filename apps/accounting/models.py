import uuid
from decimal import Decimal

from django.db import models
from django.utils.deconstruct import deconstructible

from apps.catalog.private_files import private_storage_callable
from apps.orders.models import PaymentTransaction, Refund
from apps.shops.models import Store


class Account(models.Model):
    TYPES = [("asset", "Aset"), ("liability", "Liabilitas"), ("equity", "Ekuitas"),
        ("revenue", "Pendapatan"), ("expense", "Beban")]
    store = models.ForeignKey(Store, on_delete=models.CASCADE, related_name="ledger_accounts")
    code = models.CharField(max_length=10)
    name = models.CharField(max_length=120)
    type = models.CharField(max_length=20, choices=TYPES)

    class Meta:
        ordering = ["code"]
        constraints = [models.UniqueConstraint(fields=["store", "code"],
            name="unique_store_account_code")]

    def __str__(self):
        return f"{self.code} {self.name}"


class Payout(models.Model):
    """Money a payment gateway or marketplace transferred to the seller's bank, settling the
    orders it lists. Each payout reference is recorded once per provider."""
    store = models.ForeignKey(Store, on_delete=models.PROTECT, related_name="payouts")
    provider = models.CharField(max_length=40)
    reference = models.CharField(max_length=120)
    paid_on = models.DateField()
    gross = models.DecimalField(max_digits=14, decimal_places=2)
    fees = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    net = models.DecimalField(max_digits=14, decimal_places=2)
    # The fees by ledger account ({"6110": "1500.00", …}) when the marketplace's income report
    # itemised them; empty for a plain payout file, whose fees all go to the general account.
    fee_breakdown = models.JSONField(default=dict, blank=True)
    # The money account the payout landed in (the main cash account when empty), so it can be
    # matched to that account's bank statement.
    bank_account = models.ForeignKey("BankAccount", on_delete=models.PROTECT, null=True,
        blank=True, related_name="+")
    created_by = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-paid_on", "-id"]
        constraints = [models.UniqueConstraint(fields=["store", "provider", "reference"],
            name="unique_store_payout_reference")]

    def __str__(self):
        return f"{self.provider} {self.reference}"


class PayoutLine(models.Model):
    payout = models.ForeignKey(Payout, on_delete=models.CASCADE, related_name="lines")
    # A payment is settled by exactly one payout.
    payment = models.OneToOneField(PaymentTransaction, on_delete=models.PROTECT,
        related_name="payout_line")
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    fee = models.DecimalField(max_digits=14, decimal_places=2, default=0)


# Operating expenses the seller records by hand (Biaya operasional), one ledger account each.
EXPENSE_CATEGORIES = [
    ("6200", "Gaji & upah"),
    ("6300", "Sewa tempat"),
    ("6400", "Iklan & promosi"),
    ("6410", "Iklan Shopee"),
    ("6420", "Iklan Tokopedia"),
    ("6430", "Iklan TikTok Shop"),
    ("6440", "Iklan Lazada"),
    ("6500", "Kemasan & perlengkapan"),
    ("6600", "Listrik, air & internet"),
    ("6700", "Transportasi & ongkos kirim"),
    ("6800", "Langganan aplikasi & software"),
    ("6900", "Biaya lain-lain"),
]


@deconstructible
class ExpenseReceiptPath:
    def __call__(self, instance, filename):
        import uuid

        safe = "".join(c for c in filename if c.isalnum() or c in "._- ")[:120] or "nota"
        return f"expenses/{instance.store.slug}/{uuid.uuid4().hex}/{safe}"


class Expense(models.Model):
    """An operating expense paid from the seller's bank (rent, salaries, ads...). Posted to the
    ledger when saved, so the profit and loss shows real net profit."""
    store = models.ForeignKey(Store, on_delete=models.PROTECT, related_name="expenses")
    date = models.DateField()
    category = models.CharField(max_length=10, choices=EXPENSE_CATEGORIES)
    description = models.CharField(max_length=200)
    vendor = models.CharField(max_length=120, blank=True)
    amount = models.DecimalField(max_digits=14, decimal_places=2)  # what left the bank
    input_vat = models.DecimalField(max_digits=14, decimal_places=2, default=0)  # PPN masukan
    receipt = models.FileField(upload_to=ExpenseReceiptPath(), storage=private_storage_callable,
        blank=True)
    # The money account it was paid from (the main cash account when empty).
    cost_center = models.ForeignKey("CostCenter", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="expenses", verbose_name="Pusat biaya")
    # True while the expense waits for a second person to approve it: it is not on the books yet.
    approval_pending = models.BooleanField(default=False)
    withheld = models.DecimalField(max_digits=14, decimal_places=2, default=0)  # PPh held back from the payee
    bank_account = models.ForeignKey("BankAccount", on_delete=models.PROTECT, null=True,
        blank=True, related_name="+")
    created_by = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-date", "-id"]
        constraints = [
            models.CheckConstraint(condition=models.Q(amount__gt=0), name="expense_positive"),
            models.CheckConstraint(condition=models.Q(input_vat__gte=0)
                & models.Q(input_vat__lt=models.F("amount")), name="expense_vat_within_amount"),
        ]

    def __str__(self):
        return f"{self.date} {self.description}"


class JournalEntry(models.Model):
    """A balanced double-entry posting.

    Every entry names the business document that caused it as ``source_type`` + ``source_id``
    (e.g. ``invoice`` + the invoice id). A document has at most one live entry, so posting is
    idempotent and any module (invoicing, purchasing, POS...) can post without the ledger
    importing its models. Entries are never edited: a correction supersedes the entry with a
    reversing one. The payment/refund/payout/expense links predate ``source`` and are kept for
    the pages that follow them."""
    store = models.ForeignKey(Store, on_delete=models.PROTECT, related_name="journal_entries")
    date = models.DateField()
    memo = models.CharField(max_length=300)
    source_type = models.CharField(max_length=40, blank=True)
    source_id = models.CharField(max_length=64, blank=True)
    # True once a reversing entry cancels this one; the document may then be posted again.
    superseded = models.BooleanField(default=False)
    reverses = models.OneToOneField("self", on_delete=models.PROTECT, null=True, blank=True,
        related_name="reversal")
    payment = models.OneToOneField(PaymentTransaction, on_delete=models.PROTECT, null=True,
        blank=True, related_name="journal_entry")
    refund = models.OneToOneField(Refund, on_delete=models.PROTECT, null=True, blank=True,
        related_name="journal_entry")
    payout = models.OneToOneField(Payout, on_delete=models.PROTECT, null=True, blank=True,
        related_name="journal_entry")
    expense = models.OneToOneField(Expense, on_delete=models.PROTECT, null=True, blank=True,
        related_name="journal_entry")
    cost_center = models.ForeignKey("CostCenter", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="entries")
    created_by = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-date", "-id"]
        verbose_name_plural = "journal entries"
        constraints = [models.UniqueConstraint(fields=["store", "source_type", "source_id"],
            condition=models.Q(superseded=False) & ~models.Q(source_type=""),
            name="unique_live_entry_per_source")]
        indexes = [models.Index(fields=["store", "date"], name="journal_store_date")]


class LedgerLock(models.Model):
    """Tutup buku: no entry may be posted, reversed or removed on or before this date, so a
    period already reported to the tax office cannot change afterwards."""
    store = models.OneToOneField(Store, on_delete=models.CASCADE, related_name="ledger_lock")
    locked_through = models.DateField()
    locked_by = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="+")
    updated_at = models.DateTimeField(auto_now=True)


class JournalLine(models.Model):
    entry = models.ForeignKey(JournalEntry, on_delete=models.CASCADE, related_name="lines")
    account = models.ForeignKey(Account, on_delete=models.PROTECT, related_name="lines")
    debit = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    credit = models.DecimalField(max_digits=14, decimal_places=2, default=0)

    class Meta:
        constraints = [models.CheckConstraint(name="journal_line_one_sided",
            condition=models.Q(debit__gt=0, credit=0) | models.Q(credit__gt=0, debit=0))]


# ---------------------------------------------------------------------------
# Accounts Payable (AP) — supplier bills and payments
# ---------------------------------------------------------------------------

class Supplier(models.Model):
    """A vendor or supplier the store buys from."""
    store = models.ForeignKey(Store, on_delete=models.CASCADE, related_name="suppliers")
    name = models.CharField(max_length=160)
    contact = models.CharField(max_length=120, blank=True)
    phone = models.CharField(max_length=30, blank=True)
    email = models.EmailField(blank=True)
    address = models.TextField(blank=True)
    npwp = models.CharField(max_length=20, blank=True)
    # A supplier abroad (PPh 26): its country and the tax number there (TIN), used on the bukti potong non-residen.
    country = models.CharField("Negara", max_length=60, blank=True)
    tax_id = models.CharField("Nomor pajak luar negeri (TIN)", max_length=40, blank=True)
    notes = models.TextField(blank=True)
    # The supplier's number in the old system (Accurate "V.00001"): imported bills name their supplier by it.
    code = models.CharField("Kode supplier", max_length=40, blank=True, db_index=True)
    payment_terms_days = models.PositiveSmallIntegerField("Termin (hari)", null=True, blank=True,
        help_text="Jatuh tempo tagihan bila tidak diisi.")
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name"]
        constraints = [models.UniqueConstraint(fields=["store", "name"], name="unique_store_supplier_name")]

    def __str__(self):
        return self.name


# What a supplier bill buys: stock for resale, or one of the operating expense accounts.
BILL_CATEGORIES = [("1400", "Pembelian barang dagang (persediaan)"),
    ("1460", "Ongkos angkut / bea masuk barang (dialokasikan ke persediaan)")] + EXPENSE_CATEGORIES


class Bill(models.Model):
    """A supplier invoice (AP invoice). Tracks money owed TO suppliers."""
    STATUS_DRAFT   = "draft"
    STATUS_OPEN    = "open"
    STATUS_PAID    = "paid"
    STATUS_PARTIAL = "partial"
    STATUS_OVERDUE = "overdue"
    STATUS_VOID    = "void"
    STATUS_CHOICES = [
        (STATUS_DRAFT,   "Draft"),
        (STATUS_OPEN,    "Belum Dibayar"),
        (STATUS_PAID,    "Lunas"),
        (STATUS_PARTIAL, "Bayar Sebagian"),
        (STATUS_OVERDUE, "Jatuh Tempo"),
        (STATUS_VOID,    "Dibatalkan"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    store = models.ForeignKey(Store, on_delete=models.PROTECT, related_name="bills")
    supplier = models.ForeignKey(Supplier, on_delete=models.PROTECT, related_name="bills")
    number = models.CharField(max_length=40, blank=True, help_text="Nomor faktur dari supplier")
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=STATUS_OPEN)
    category = models.CharField(max_length=10, choices=BILL_CATEGORIES, default="1400")
    bill_date = models.DateField()
    due_date = models.DateField(null=True, blank=True)
    subtotal = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    tax = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    total = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    notes = models.TextField(blank=True)
    # Saldo awal: an unpaid bill carried over from the old books (books Utang usaha / Modal pemilik only).
    is_opening = models.BooleanField(default=False)
    # A bill in a foreign currency (``accounting/fx.py``): the amounts above stay in the book currency at ``rate``
    # (book currency per 1 unit on the bill date), so every report, aging and stock cost reads them unchanged;
    # ``foreign_total`` is what the supplier asks in ``currency``. Empty currency = the book currency.
    currency = models.CharField(max_length=3, blank=True)
    rate = models.DecimalField(max_digits=18, decimal_places=6, null=True, blank=True)
    foreign_total = models.DecimalField(max_digits=16, decimal_places=2, null=True, blank=True)
    cost_center = models.ForeignKey("CostCenter", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="bills", verbose_name="Pusat biaya")
    created_by = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-bill_date", "-created_at"]

    def __str__(self):
        return f"Bill {self.number or str(self.id)[:8]} — {self.supplier.name}"

    @property
    def amount_paid(self):
        from decimal import Decimal
        return sum((p.amount for p in self.payments.all()), Decimal(0))

    @property
    def amount_credited(self):
        """What debit notes (goods or charges sent back to the supplier) took off this bill; the part of a note above
        what was still owed became a supplier credit (``DebitNote.credit_amount``) and is not counted here."""
        from decimal import Decimal
        return sum((n.total - n.credit_amount for n in self.debit_notes.all() if n.status == "issued"), Decimal(0))

    @property
    def amount_due(self):
        return self.total - self.amount_paid - self.amount_credited


class BillItem(models.Model):
    """One line on a supplier bill."""
    bill = models.ForeignKey(Bill, on_delete=models.CASCADE, related_name="items")
    description = models.CharField(max_length=200)
    quantity = models.DecimalField(max_digits=10, decimal_places=2, default=1)
    unit_price = models.DecimalField(max_digits=14, decimal_places=2)
    line_total = models.DecimalField(max_digits=14, decimal_places=2)
    # Goods bought: the product (and variant) this line puts on the shelf once received.
    product = models.ForeignKey("catalog.Product", on_delete=models.PROTECT, null=True,
        blank=True, related_name="+")
    variant = models.ForeignKey("catalog.ProductVariant", on_delete=models.PROTECT, null=True,
        blank=True, related_name="+")
    received_quantity = models.PositiveIntegerField(default=0)
    foreign_unit_price = models.DecimalField(max_digits=16, decimal_places=4, null=True, blank=True)

    class Meta:
        ordering = ["id"]

    def __str__(self):
        return f"{self.description} ×{self.quantity}"


class BillPayment(models.Model):
    """A payment made against a supplier bill."""
    METHOD_CHOICES = [
        ("transfer", "Transfer Bank"),
        ("cash", "Tunai"),
        ("other", "Lainnya"),
        ("advance", "Uang muka"),
    ]
    bill = models.ForeignKey(Bill, on_delete=models.CASCADE, related_name="payments")
    # Settled from a down payment made earlier (``supplier_advances.apply``): no money moves, Uang muka
    # pembelian (1350) is credited instead of a bank.
    advance = models.ForeignKey("SupplierAdvance", on_delete=models.PROTECT, null=True, blank=True,
        related_name="applications")
    paid_on = models.DateField()
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    method = models.CharField(max_length=20, choices=METHOD_CHOICES, default="transfer")
    reference = models.CharField(max_length=120, blank=True)
    note = models.CharField(max_length=200, blank=True)
    bank_account = models.ForeignKey("BankAccount", on_delete=models.PROTECT, null=True,
        blank=True, related_name="+")
    withheld = models.DecimalField(max_digits=14, decimal_places=2, default=0)  # PPh held back from this payment
    # A payment on a foreign-currency bill: ``foreign_amount`` at ``rate`` left the bank; ``amount`` is the part of
    # the bill (book currency, at the bill's rate) it settles; the difference is ``fx_difference`` (loss > 0).
    foreign_amount = models.DecimalField(max_digits=16, decimal_places=2, null=True, blank=True)
    rate = models.DecimalField(max_digits=18, decimal_places=6, null=True, blank=True)
    fx_difference = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    recorded_by = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["paid_on", "id"]
        constraints = [models.CheckConstraint(condition=models.Q(amount__gt=0), name="bill_payment_positive")]


# ---------------------------------------------------------------------------
# Kas & bank: accounts, money in/out, bank statements and reconciliation
# ---------------------------------------------------------------------------

class BankAccount(models.Model):
    """A place money sits: a bank account, petty cash, or an e-wallet. Each has its own ledger
    account (1100 for the first, then 1101, 1102...), so balances and reconciliation are per
    account while reports still add them up as cash."""
    KINDS = [("bank", "Rekening bank"), ("cash", "Kas tunai"), ("ewallet", "E-wallet")]
    store = models.ForeignKey(Store, on_delete=models.CASCADE, related_name="bank_accounts")
    account = models.OneToOneField(Account, on_delete=models.PROTECT, related_name="bank_account")
    name = models.CharField(max_length=120)
    kind = models.CharField(max_length=10, choices=KINDS, default="bank")
    bank_name = models.CharField(max_length=60, blank=True)
    account_number = models.CharField(max_length=40, blank=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["account__code"]

    def __str__(self):
        return self.name

    @property
    def holder(self):
        """Whose account it is, for a document a buyer pays from: known only when Pengaturan > Pembayaran has the same
        number with its holder. ``name`` is the store's own label ("BCA Operasional") and is never printed as "a.n."."""
        def digits(text):
            return "".join(c for c in text or "" if c.isdigit())
        settings = getattr(self.store, "payment_settings", None)
        same = settings and digits(self.account_number) and digits(settings.bank_account_number) == digits(self.account_number)
        return settings.bank_account_holder if same else ""


class CashTransaction(models.Model):
    """Terima uang, kirim uang, or a transfer between the store's own accounts: money that moves
    without an invoice or bill (owner capital, bank interest, admin fees, a cash purchase)."""
    RECEIVE, SPEND, TRANSFER = "receive", "spend", "transfer"
    KINDS = [(RECEIVE, "Terima uang"), (SPEND, "Kirim uang"), (TRANSFER, "Transfer antar rekening")]
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    store = models.ForeignKey(Store, on_delete=models.PROTECT, related_name="cash_transactions")
    kind = models.CharField(max_length=10, choices=KINDS)
    bank_account = models.ForeignKey(BankAccount, on_delete=models.PROTECT, related_name="+")
    to_bank_account = models.ForeignKey(BankAccount, on_delete=models.PROTECT, null=True,
        blank=True, related_name="+")
    date = models.DateField()
    contact = models.CharField(max_length=160, blank=True)
    reference = models.CharField(max_length=120, blank=True)
    description = models.CharField(max_length=300, blank=True)
    subtotal = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    tax = models.DecimalField(max_digits=14, decimal_places=2, default=0)  # PPN on the lines
    total = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    voided = models.BooleanField(default=False)
    created_by = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-date", "-created_at"]
        constraints = [models.CheckConstraint(condition=models.Q(total__gt=0),
            name="cash_transaction_positive")]

    def __str__(self):
        return f"{self.get_kind_display()} {self.total}"


class CashTransactionLine(models.Model):
    transaction = models.ForeignKey(CashTransaction, on_delete=models.CASCADE, related_name="lines")
    account = models.ForeignKey(Account, on_delete=models.PROTECT, related_name="+")
    description = models.CharField(max_length=200, blank=True)
    amount = models.DecimalField(max_digits=14, decimal_places=2)

    class Meta:
        ordering = ["id"]


class BankStatementLine(models.Model):
    """One line of a bank statement (mutasi rekening) imported from the bank's CSV. Matching it
    to the ledger line it stands for is what reconciles the account."""
    UNMATCHED, MATCHED, IGNORED = "unmatched", "matched", "ignored"
    STATUSES = [(UNMATCHED, "Belum dicocokkan"), (MATCHED, "Cocok"), (IGNORED, "Diabaikan")]
    store = models.ForeignKey(Store, on_delete=models.CASCADE, related_name="+")
    bank_account = models.ForeignKey(BankAccount, on_delete=models.CASCADE,
        related_name="statement_lines")
    date = models.DateField()
    description = models.CharField(max_length=300)
    reference = models.CharField(max_length=120, blank=True)
    amount = models.DecimalField(max_digits=14, decimal_places=2)  # + money in, − money out
    balance = models.DecimalField(max_digits=16, decimal_places=2, null=True, blank=True)
    import_key = models.CharField(max_length=64)  # the same mutation is imported only once
    status = models.CharField(max_length=10, choices=STATUSES, default=UNMATCHED)
    matched_line = models.OneToOneField(JournalLine, on_delete=models.SET_NULL, null=True,
        blank=True, related_name="statement_line")
    matched_by = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="+")
    matched_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["date", "id"]
        constraints = [models.UniqueConstraint(fields=["bank_account", "import_key"],
            name="unique_statement_line")]


class BankMatchLine(models.Model):
    """A further ledger line one statement line stands for (``recon_engine``): one transfer that paid three
    invoices, one deposit of two receipts. ``BankStatementLine.matched_line`` holds the first, these the rest, so
    a line here is bank-matched exactly like a ``matched_line`` (``bank.is_matched``)."""
    statement_line = models.ForeignKey(BankStatementLine, on_delete=models.CASCADE, related_name="extra_lines")
    journal_line = models.OneToOneField(JournalLine, on_delete=models.CASCADE, related_name="bank_match")


class BankRule(models.Model):
    """Aturan mutasi: a statement line whose description holds every word is booked to ``account_code`` (bank
    admin fee, interest, a monthly rent). ``auto`` books it in Cocokkan otomatis; otherwise it is only offered."""
    IN, OUT, ANY = "in", "out", "any"
    DIRECTIONS = [(IN, "Uang masuk"), (OUT, "Uang keluar"), (ANY, "Masuk atau keluar")]
    store = models.ForeignKey(Store, on_delete=models.CASCADE, related_name="+")
    bank_account = models.ForeignKey(BankAccount, on_delete=models.CASCADE, null=True, blank=True,
        related_name="rules")  # empty = every account of the company
    words = models.CharField(max_length=200)
    direction = models.CharField(max_length=3, choices=DIRECTIONS, default=ANY)
    account_code = models.CharField(max_length=10)
    description = models.CharField(max_length=200, blank=True)
    auto = models.BooleanField(default=True)
    used = models.PositiveIntegerField(default=0)
    created_by = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-used", "id"]

    def __str__(self):
        return self.words


# ---------------------------------------------------------------------------
# Aset tetap: fixed assets and their monthly straight-line depreciation
# ---------------------------------------------------------------------------

# Kelompok harta berwujud bukan bangunan (PMK 72/2023), with their useful life in years.
ASSET_GROUPS = [
    ("1", "Kelompok 1 · 4 tahun (laptop, HP, perabot ringan)", 4),
    ("2", "Kelompok 2 · 8 tahun (kendaraan, mesin ringan, AC)", 8),
    ("3", "Kelompok 3 · 16 tahun (mesin produksi berat)", 16),
    ("4", "Kelompok 4 · 20 tahun (alat berat)", 20),
    ("b", "Bangunan permanen · 20 tahun", 20),
    ("x", "Lainnya (masa manfaat sendiri)", 0),
]


class FixedAsset(models.Model):
    ACTIVE, DISPOSED = "active", "disposed"
    STATUSES = [(ACTIVE, "Aktif"), (DISPOSED, "Dilepas")]
    store = models.ForeignKey(Store, on_delete=models.PROTECT, related_name="fixed_assets")
    name = models.CharField(max_length=160)
    number = models.CharField(max_length=40, blank=True)
    group = models.CharField(max_length=2, choices=[(c, label) for c, label, _ in ASSET_GROUPS],
        default="1")
    acquired_on = models.DateField()
    cost = models.DecimalField(max_digits=14, decimal_places=2)
    residual_value = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    useful_life_months = models.PositiveIntegerField()
    # Where the purchase was paid from (a cash/bank account, utang usaha, or modal pemilik).
    paid_from = models.ForeignKey(Account, on_delete=models.PROTECT, related_name="+")
    status = models.CharField(max_length=10, choices=STATUSES, default=ACTIVE)
    disposed_on = models.DateField(null=True, blank=True)
    disposal_amount = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    disposal_to = models.ForeignKey(Account, on_delete=models.PROTECT, null=True, blank=True,
        related_name="+")
    notes = models.TextField(blank=True)
    # An asset brought in from the old books on the Saldo awal date: its cost and the depreciation accumulated
    # until then are in the Saldo awal entry (1600 / 1690), so no purchase is booked and only the life left after
    # ``opening_on`` is depreciated here.
    opening_on = models.DateField(null=True, blank=True)
    opening_accumulated = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    created_by = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-acquired_on", "-id"]
        constraints = [
            models.CheckConstraint(condition=models.Q(cost__gt=0), name="asset_cost_positive"),
            models.CheckConstraint(condition=models.Q(residual_value__gte=0)
                & models.Q(residual_value__lt=models.F("cost")), name="asset_residual_below_cost"),
            models.CheckConstraint(condition=models.Q(useful_life_months__gt=0),
                name="asset_life_positive"),
        ]

    def __str__(self):
        return self.name


class CostCenter(models.Model):
    """A branch, outlet or department that costs are tracked and budgeted for."""
    store = models.ForeignKey(Store, on_delete=models.CASCADE, related_name="cost_centers")
    code = models.CharField(max_length=12)
    name = models.CharField(max_length=80)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["name"]
        constraints = [models.UniqueConstraint(fields=["store", "code"], name="unique_cost_center_code")]

    def __str__(self):
        return f"{self.code} · {self.name}"


class BudgetLine(models.Model):
    """What the store planned to spend (or earn) on one account in one month, optionally for one
    cost centre. Compared with the ledger in Anggaran vs realisasi."""
    store = models.ForeignKey(Store, on_delete=models.CASCADE, related_name="budget_lines")
    year = models.PositiveSmallIntegerField()
    month = models.PositiveSmallIntegerField()
    account = models.ForeignKey(Account, on_delete=models.PROTECT, related_name="budget_lines")
    cost_center = models.ForeignKey(CostCenter, on_delete=models.CASCADE, null=True, blank=True,
        related_name="budget_lines")
    amount = models.DecimalField(max_digits=16, decimal_places=2)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["store", "year", "month", "account", "cost_center"],
                name="unique_budget_line"),
            models.UniqueConstraint(fields=["store", "year", "month", "account"],
                condition=models.Q(cost_center__isnull=True), name="unique_budget_line_no_center"),
            models.CheckConstraint(condition=models.Q(month__gte=1, month__lte=12), name="budget_month_valid"),
        ]


@deconstructible
class AttachmentPath:
    def __call__(self, instance, filename):
        import uuid

        safe = "".join(c for c in filename if c.isalnum() or c in "._- ")[:120] or "lampiran"
        return f"attachments/{instance.store.slug}/{instance.kind}/{uuid.uuid4().hex}/{safe}"


class Attachment(models.Model):
    """A supporting document (supplier invoice, receipt, transfer proof, contract) kept with the
    record it supports, for the audit. Stored privately: only the store's team can open it."""
    KINDS = [("bill", "Tagihan supplier"), ("journal", "Jurnal"), ("cash", "Transaksi kas"),
        ("invoice", "Invoice penjualan")]
    store = models.ForeignKey(Store, on_delete=models.CASCADE, related_name="attachments")
    kind = models.CharField(max_length=12, choices=KINDS)
    object_id = models.CharField(max_length=64)
    file = models.FileField(upload_to=AttachmentPath(), storage=private_storage_callable)
    name = models.CharField(max_length=160)
    size = models.PositiveIntegerField(default=0)
    note = models.CharField(max_length=200, blank=True)
    uploaded_by = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["store", "kind", "object_id"])]


class ApprovalPolicy(models.Model):
    """From what amount an action needs a second person to approve it (maker and checker)."""
    KINDS = [("bill_payment", "Pembayaran tagihan supplier"), ("expense", "Biaya operasional"),
        ("journal", "Jurnal manual"), ("invoice_void", "Pembatalan invoice"),
        ("bill_void", "Pembatalan tagihan supplier"), ("invoice_writeoff", "Hapus piutang invoice"), ("pos_shift_variance", "Selisih kas tutup shift kasir"),
        ("payroll", "Posting penggajian"), ("stock_adjustment", "Penyesuaian stok"),
        ("commission_pay", "Pembayaran komisi penjual"), ("invoice_issue", "Penerbitan invoice penjualan"),
        ("credit_limit", "Kenaikan batas kredit pelanggan"),
        ("intercompany", "Transaksi antar perusahaan")]
    store = models.ForeignKey(Store, on_delete=models.CASCADE, related_name="approval_policies")
    kind = models.CharField(max_length=20, choices=KINDS)
    threshold = models.DecimalField(max_digits=16, decimal_places=2, default=0,
        help_text="Persetujuan diminta untuk jumlah sebesar ini atau lebih. 0 berarti semuanya.")
    enabled = models.BooleanField(default=False)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["store", "kind"], name="unique_approval_policy")]


class ApprovalRequest(models.Model):
    """A pending action: what was asked, by whom, and what was decided. The action runs only when a
    different person approves it, and runs as the person who asked."""
    PENDING, APPROVED, REJECTED = "pending", "approved", "rejected"
    STATUS = [(PENDING, "Menunggu"), (APPROVED, "Disetujui"), (REJECTED, "Ditolak")]
    store = models.ForeignKey(Store, on_delete=models.CASCADE, related_name="approval_requests")
    kind = models.CharField(max_length=20, choices=ApprovalPolicy.KINDS)
    amount = models.DecimalField(max_digits=16, decimal_places=2)
    summary = models.CharField(max_length=300)
    payload = models.JSONField(default=dict)
    status = models.CharField(max_length=10, choices=STATUS, default=PENDING, db_index=True)
    requester = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True, related_name="+")
    decided_by = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="+")
    decided_at = models.DateTimeField(null=True, blank=True)
    decision_note = models.CharField(max_length=300, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]


WITHHOLDING_KINDS = [
    ("pph23_jasa", "PPh 23 · jasa (2%)", "PPh 23", Decimal(2)),
    ("pph23_royalti", "PPh 23 · royalti, bunga, hadiah (15%)", "PPh 23", Decimal(15)),
    ("pph4_2_sewa", "PPh 4(2) · sewa tanah/bangunan (10%)", "PPh 4(2)", Decimal(10)),
    # Jasa konstruksi, PP 9/2022 Pasal 3: the rate follows the kind of work and the contractor's certificate.
    ("pph4_2_konstruksi", "PPh 4(2) · konstruksi: pelaksana kecil / perorangan bersertifikat (1,75%)", "PPh 4(2)",
        Decimal("1.75")),
    ("pph4_2_konstr_265", ("PPh 4(2) · konstruksi: pelaksana menengah/besar/spesialis, terintegrasi bersertifikat "
        "(2,65%)"), "PPh 4(2)", Decimal("2.65")),
    ("pph4_2_konstr_4", "PPh 4(2) · konstruksi: pelaksana atau terintegrasi tanpa sertifikat (4%)", "PPh 4(2)",
        Decimal(4)),
    ("pph4_2_konsultan", "PPh 4(2) · konsultansi konstruksi bersertifikat (3,5%)", "PPh 4(2)", Decimal("3.5")),
    ("pph4_2_konsultan_6", "PPh 4(2) · konsultansi konstruksi tanpa sertifikat (6%)", "PPh 4(2)", Decimal(6)),
    # PPh 21 of employees comes from Penggajian only (TER, December Pasal 17).
    ("pph21", "PPh 21 · pegawai (dari penggajian)", "PPh 21", Decimal(5)),
    # PMK 168/2023 Pasal 12 ayat 3: a person who is not an employee (honorarium, tenaga ahli, freelancer) is withheld
    # Pasal 17 rates on 50% of the gross, per payment, not cumulative. Rate 0 = computed (withholding.compute).
    ("pph21_bukan_pegawai", ("PPh 21 · bukan pegawai: honorarium, tenaga ahli, jasa perorangan (50% × tarif Pasal "
        "17)"), "PPh 21", Decimal(0)),
    # Paid to a party abroad (jasa, royalti, bunga, sewa harta selain tanah/bangunan): 20%, or the tax-treaty rate
    # when the payee gave a valid Form DGT (SKD). Reported in Coretax as bukti potong non-residen (BPNR).
    ("pph26", "PPh 26 · jasa, royalti, bunga ke luar negeri (20% atau tarif P3B)", "PPh 26", Decimal(20)),
    ("lainnya", "PPh lain dari saldo awal (belum disetor)", "PPh", Decimal(0)),
]
# What a person may pick when paying a bill or an expense: employees' PPh 21 comes from payroll, "lainnya" only
# from the opening balance.
PAYMENT_WITHHOLDING_KINDS = [row for row in WITHHOLDING_KINDS if row[0] not in ("pph21", "lainnya")]


class WithholdingDeposit(models.Model):
    """The PPh held back from payments, paid to the tax office (setor, with an NTPN)."""
    store = models.ForeignKey(Store, on_delete=models.PROTECT, related_name="withholding_deposits")
    date = models.DateField()
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    bank_account = models.ForeignKey("BankAccount", on_delete=models.PROTECT, null=True, blank=True,
        related_name="+")
    reference = models.CharField(max_length=60, blank=True, help_text="NTPN / nomor bukti penerimaan negara")
    created_by = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)


class Withholding(models.Model):
    """PPh withheld from a payment to a supplier or payee, with its bukti potong."""
    store = models.ForeignKey(Store, on_delete=models.PROTECT, related_name="withholdings")
    kind = models.CharField(max_length=20, choices=[(code, label) for code, label, _t, _r in WITHHOLDING_KINDS])
    date = models.DateField()
    base = models.DecimalField(max_digits=14, decimal_places=2)    # DPP the rate applies to
    rate = models.DecimalField(max_digits=5, decimal_places=2)
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    payee_name = models.CharField(max_length=160)
    payee_npwp = models.CharField(max_length=40, blank=True)       # NPWP/NIK, or the TIN abroad for PPh 26
    payee_country = models.CharField(max_length=60, blank=True)    # PPh 26: the payee's country
    number = models.CharField(max_length=40, blank=True)           # nomor bukti potong
    source_type = models.CharField(max_length=20)                  # bill_payment | expense
    source_id = models.CharField(max_length=64)
    deposit = models.ForeignKey(WithholdingDeposit, on_delete=models.PROTECT, null=True, blank=True,
        related_name="items")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-date", "-id"]
        constraints = [models.UniqueConstraint(fields=["source_type", "source_id"], name="one_withholding_per_source")]

    @property
    def tax_name(self):
        return next((t for code, _l, t, _r in WITHHOLDING_KINDS if code == self.kind), "PPh")


class GoodsReceipt(models.Model):
    """Penerimaan barang: goods that arrived before the supplier's bill. It puts the stock on the
    shelf and books Persediaan against "Barang diterima belum ditagih" (GRNI); the bill, when it
    comes, clears that liability into Utang usaha."""
    STATUS_OPEN, STATUS_BILLED = "open", "billed"
    STATUS_CHOICES = [(STATUS_OPEN, "Belum ditagih"), (STATUS_BILLED, "Sudah ditagih")]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    store = models.ForeignKey(Store, on_delete=models.PROTECT, related_name="goods_receipts")
    supplier = models.ForeignKey(Supplier, on_delete=models.PROTECT, related_name="goods_receipts")
    number = models.CharField(max_length=40, blank=True, help_text="Nomor surat jalan supplier")
    received_on = models.DateField()
    warehouse = models.ForeignKey("catalog.Warehouse", on_delete=models.PROTECT, null=True, blank=True,
        related_name="+")
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=STATUS_OPEN)
    bill = models.OneToOneField(Bill, on_delete=models.PROTECT, null=True, blank=True,
        related_name="goods_receipt")
    purchase_order = models.ForeignKey("PurchaseOrder", on_delete=models.PROTECT, null=True, blank=True,
        related_name="receipts")
    notes = models.TextField(blank=True)
    created_by = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-received_on", "-created_at"]

    def __str__(self):
        return f"Penerimaan {self.number or str(self.id)[:8]} — {self.supplier.name}"

    @property
    def value(self):
        from decimal import Decimal
        return sum((line.line_total for line in self.lines.all()), Decimal(0))


class GoodsReceiptLine(models.Model):
    receipt = models.ForeignKey(GoodsReceipt, on_delete=models.CASCADE, related_name="lines")
    product = models.ForeignKey("catalog.Product", on_delete=models.PROTECT, related_name="+")
    variant = models.ForeignKey("catalog.ProductVariant", on_delete=models.PROTECT, null=True, blank=True,
        related_name="+")
    description = models.CharField(max_length=200)
    quantity = models.PositiveIntegerField()
    unit_cost = models.DecimalField(max_digits=14, decimal_places=2)
    # The lot (batch) and expiry date of a lot-tracked product (``orders/lots.py``).
    lot_code = models.CharField(max_length=60, blank=True)
    expiry_date = models.DateField(null=True, blank=True)
    po_line = models.ForeignKey("PurchaseOrderLine", on_delete=models.PROTECT, null=True, blank=True,
        related_name="receipt_lines")

    class Meta:
        ordering = ["id"]

    @property
    def line_total(self):
        return self.quantity * self.unit_cost


class IdempotencyKey(models.Model):
    """A form submission that already ran. A retry or double-click carrying the same key gets the
    first result back instead of creating a second invoice, bill, receipt or payment."""
    store = models.ForeignKey(Store, on_delete=models.CASCADE, related_name="+")
    scope = models.CharField(max_length=40)
    key = models.CharField(max_length=64)
    result_id = models.CharField(max_length=64, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["store", "scope", "key"], name="unique_idempotency_key")]


class IntercompanyTransfer(models.Model):
    """Goods sold from one brand to another brand of the same Organization. Each brand is its own
    legal entity with its own books: the seller books a receivable, the sale and its HPP; the buyer
    books the stock and a payable. A transfer is never edited; a return is a transfer back."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey("shops.Organization", on_delete=models.PROTECT, related_name="+")
    from_store = models.ForeignKey(Store, on_delete=models.PROTECT, related_name="transfers_out")
    to_store = models.ForeignKey(Store, on_delete=models.PROTECT, related_name="transfers_in")
    number = models.CharField(max_length=40, blank=True)
    transfer_date = models.DateField()
    notes = models.TextField(blank=True)
    created_by = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-transfer_date", "-created_at"]
        constraints = [models.CheckConstraint(condition=~models.Q(from_store=models.F("to_store")),
            name="intercompany_two_different_stores")]

    @property
    def price_total(self):
        from decimal import Decimal
        return sum((line.quantity * line.unit_price for line in self.lines.all()), Decimal(0))

    @property
    def cost_total(self):
        from decimal import Decimal
        return sum((line.quantity * line.unit_cost for line in self.lines.all()), Decimal(0))


class IntercompanyLine(models.Model):
    transfer = models.ForeignKey(IntercompanyTransfer, on_delete=models.CASCADE, related_name="lines")
    from_product = models.ForeignKey("catalog.Product", on_delete=models.PROTECT, related_name="+")
    to_product = models.ForeignKey("catalog.Product", on_delete=models.PROTECT, related_name="+")
    sku = models.CharField(max_length=60)
    description = models.CharField(max_length=200)
    quantity = models.PositiveIntegerField()
    unit_cost = models.DecimalField(max_digits=14, decimal_places=2)   # the seller's average cost
    unit_price = models.DecimalField(max_digits=14, decimal_places=2)  # the transfer price

    class Meta:
        ordering = ["id"]

    @property
    def value(self):
        return self.quantity * self.unit_price


class PurchaseOrder(models.Model):
    """Pesanan pembelian: what was ordered from a supplier and not yet received. It books nothing:
    the ledger moves at the goods receipt (Persediaan / GRNI) and at the bill (GRNI / Utang usaha).
    Receiving is partial and repeatable until every line is in, or the rest is closed."""
    OPEN, PARTIAL, RECEIVED, CLOSED, CANCELLED = "open", "partial", "received", "closed", "cancelled"
    STATUS_CHOICES = [(OPEN, "Dipesan"), (PARTIAL, "Diterima sebagian"), (RECEIVED, "Diterima semua"),
        (CLOSED, "Ditutup (sisa dibatalkan)"), (CANCELLED, "Dibatalkan")]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    store = models.ForeignKey(Store, on_delete=models.PROTECT, related_name="purchase_orders")
    supplier = models.ForeignKey(Supplier, on_delete=models.PROTECT, related_name="purchase_orders")
    number = models.CharField(max_length=40)
    order_date = models.DateField()
    expected_on = models.DateField(null=True, blank=True)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=OPEN)
    notes = models.TextField(blank=True)
    # Where the goods are going (a reorder rule for that warehouse counts them as on the way); the receipt
    # dialog starts on it. Empty: decided when the goods arrive.
    warehouse = models.ForeignKey("catalog.Warehouse", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="+")
    created_by = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-order_date", "-created_at"]
        constraints = [models.UniqueConstraint(fields=["store", "number"], name="unique_po_number_per_store")]

    def __str__(self):
        return f"{self.number} — {self.supplier.name}"

    @property
    def value(self):
        from decimal import Decimal
        return sum((line.quantity * line.unit_cost for line in self.lines.all()), Decimal(0))

    @property
    def is_receivable(self):
        return self.status in (self.OPEN, self.PARTIAL)


class PurchaseOrderLine(models.Model):
    po = models.ForeignKey(PurchaseOrder, on_delete=models.CASCADE, related_name="lines")
    product = models.ForeignKey("catalog.Product", on_delete=models.PROTECT, related_name="+")
    variant = models.ForeignKey("catalog.ProductVariant", on_delete=models.PROTECT, null=True, blank=True,
        related_name="+")
    description = models.CharField(max_length=200)
    quantity = models.PositiveIntegerField()      # base units (pcs), what receipts count
    unit_cost = models.DecimalField(max_digits=14, decimal_places=2)   # per base unit
    received_quantity = models.PositiveIntegerField(default=0)
    # Ordered in a larger unit (2 dus of 12): shown to the supplier that way; the figures above are in pcs.
    unit_name = models.CharField(max_length=20, blank=True)
    unit_factor = models.PositiveIntegerField(default=1)

    class Meta:
        ordering = ["id"]
        constraints = [models.CheckConstraint(condition=models.Q(received_quantity__lte=models.F("quantity")),
            name="po_received_lte_ordered")]

    @property
    def ordered_in_unit(self):
        """"2 dus" when ordered by the dus, else ""."""
        if self.unit_factor > 1 and self.unit_name:
            return f"{self.quantity // self.unit_factor} {self.unit_name}"
        return ""

    @property
    def remaining(self):
        return self.quantity - self.received_quantity

    @property
    def line_total(self):
        return self.quantity * self.unit_cost

    @property
    def billed_quantity(self):
        return sum(rl.quantity for rl in self.receipt_lines.select_related("receipt") if rl.receipt.bill_id)


class DebitNote(models.Model):
    """Nota debit: goods (or a charge) sent back to a supplier against one of its bills. It lowers what
    is owed, takes the returned stock off the shelf at the bill's price, and reverses the PPN masukan
    when the bill credited it. A note cannot exceed what is still unpaid on the bill, and is never
    edited: a mistake is voided (``supplier_notes.void_debit_note``: stock back, entry reversed) and made again."""
    ISSUED, VOID = "issued", "void"
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    store = models.ForeignKey(Store, on_delete=models.PROTECT, related_name="debit_notes")
    supplier = models.ForeignKey(Supplier, on_delete=models.PROTECT, related_name="debit_notes")
    bill = models.ForeignKey(Bill, on_delete=models.PROTECT, related_name="debit_notes")
    number = models.CharField(max_length=40)
    note_date = models.DateField()
    reason = models.CharField(max_length=200)
    status = models.CharField(max_length=10, default=ISSUED)
    subtotal = models.DecimalField(max_digits=14, decimal_places=2)
    tax = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    total = models.DecimalField(max_digits=14, decimal_places=2)
    # Returned goods worth more than the bill still owed (it was paid): that part is a supplier credit, a
    # ``SupplierAdvance`` with ``debit_note`` set, booked to Uang muka pembelian (1350) instead of Utang usaha.
    credit_amount = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    created_by = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    voided_at = models.DateTimeField(null=True, blank=True)
    voided_by = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    void_reason = models.CharField(max_length=200, blank=True)

    class Meta:
        ordering = ["-note_date", "-created_at"]
        constraints = [models.UniqueConstraint(fields=["store", "number"], name="unique_debit_note_number")]


class DebitNoteItem(models.Model):
    note = models.ForeignKey(DebitNote, on_delete=models.CASCADE, related_name="items")
    bill_item = models.ForeignKey(BillItem, on_delete=models.PROTECT, related_name="returns")
    description = models.CharField(max_length=200)
    quantity = models.DecimalField(max_digits=10, decimal_places=2)
    unit_price = models.DecimalField(max_digits=14, decimal_places=2)
    line_total = models.DecimalField(max_digits=14, decimal_places=2)


class SupplierAdvance(models.Model):
    """Uang muka pembelian: money paid to a supplier before its bill (a DP on an order, an import paid ahead).
    Booked Uang muka pembelian (1350) / bank; later taken off the supplier's bills (``BillPayment.advance``,
    Utang usaha / 1350) or paid back by the supplier (``SupplierAdvanceRefund``, bank / 1350). Never edited:
    an unused one paid by mistake is voided (entry reversed), kept with who and why."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    store = models.ForeignKey(Store, on_delete=models.PROTECT, related_name="supplier_advances")
    supplier = models.ForeignKey(Supplier, on_delete=models.PROTECT, related_name="advances")
    purchase_order = models.ForeignKey("PurchaseOrder", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="advances")
    # A credit left by a debit note on a paid bill: no money left the bank, the note's own entry booked it.
    debit_note = models.OneToOneField("DebitNote", on_delete=models.PROTECT, null=True, blank=True,
        related_name="supplier_credit")
    number = models.CharField(max_length=40)
    paid_on = models.DateField()
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    bank_account = models.ForeignKey("BankAccount", on_delete=models.PROTECT, null=True, blank=True, related_name="+")
    method = models.CharField(max_length=20, default="transfer")
    reference = models.CharField(max_length=120, blank=True)
    note = models.CharField(max_length=200, blank=True)
    created_by = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    voided_at = models.DateTimeField(null=True, blank=True)
    voided_by = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    void_reason = models.CharField(max_length=200, blank=True)

    class Meta:
        ordering = ["-paid_on", "-created_at"]
        constraints = [models.UniqueConstraint(fields=["store", "number"], name="unique_supplier_advance_number"),
            models.CheckConstraint(condition=models.Q(amount__gt=0), name="supplier_advance_positive")]

    def __str__(self):
        return f"Uang muka {self.number} {self.supplier.name}"

    @property
    def is_void(self):
        return self.voided_at is not None

    @property
    def used(self):
        from decimal import Decimal
        return sum((p.amount for p in self.applications.all()), Decimal(0))

    @property
    def refunded(self):
        from decimal import Decimal
        return sum((r.amount for r in self.refunds.all()), Decimal(0))

    @property
    def remaining(self):
        from decimal import Decimal
        return Decimal(0) if self.is_void else self.amount - self.used - self.refunded


class SupplierAdvanceRefund(models.Model):
    """Part of an unused down payment the supplier sent back: bank / Uang muka pembelian."""
    advance = models.ForeignKey(SupplierAdvance, on_delete=models.PROTECT, related_name="refunds")
    received_on = models.DateField()
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    bank_account = models.ForeignKey("BankAccount", on_delete=models.PROTECT, null=True, blank=True, related_name="+")
    note = models.CharField(max_length=200, blank=True)
    created_by = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["received_on", "id"]
        constraints = [models.CheckConstraint(condition=models.Q(amount__gt=0), name="supplier_advance_refund_positive")]


class StockCount(models.Model):
    """Stok opname as a document: a warehouse is counted, the differences are reviewed, and a different
    person approves. Approval moves the stock (``opname`` movements) and books the value of the
    difference (Selisih persediaan / Persediaan). Lines freeze the system quantity when the count was
    opened, so sales while counting are not overwritten: the difference is applied on top of today's stock."""
    DRAFT, APPROVED, CANCELLED = "draft", "approved", "cancelled"
    STATUS_CHOICES = [(DRAFT, "Sedang dihitung"), (APPROVED, "Disetujui"), (CANCELLED, "Dibatalkan")]
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    store = models.ForeignKey(Store, on_delete=models.PROTECT, related_name="stock_counts")
    warehouse = models.ForeignKey("catalog.Warehouse", on_delete=models.PROTECT, related_name="+")
    number = models.CharField(max_length=40)
    count_date = models.DateField()
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=DRAFT)
    notes = models.CharField(max_length=300, blank=True)
    created_by = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    approved_by = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    approved_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-count_date", "-created_at"]
        constraints = [models.UniqueConstraint(fields=["store", "number"], name="unique_stock_count_number")]


class StockCountLine(models.Model):
    count = models.ForeignKey(StockCount, on_delete=models.CASCADE, related_name="lines")
    product = models.ForeignKey("catalog.Product", on_delete=models.PROTECT, related_name="+")
    # A size or colour counted in that warehouse (its ``VariantStock`` row); ``product`` is its parent.
    variant = models.ForeignKey("catalog.ProductVariant", on_delete=models.PROTECT, null=True, blank=True,
        related_name="+")
    system_qty = models.IntegerField()
    counted_qty = models.IntegerField(null=True, blank=True)
    unit_cost = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)  # frozen at approval

    @property
    def label(self):
        return f"{self.product.name} / {self.variant.name}" if self.variant_id else self.product.name

    @property
    def sku(self):
        return self.variant.sku if self.variant_id else self.product.sku

    class Meta:
        ordering = ["product__name", "id"]

    @property
    def difference(self):
        return None if self.counted_qty is None else self.counted_qty - self.system_qty


class StockAdjustment(models.Model):
    """Penyesuaian stok: a stock change that no purchase, sale, transfer or count explains (goods damaged,
    lost, given away as samples, taken by the owner, found, or stock that was never recorded), as a numbered
    document with a reason. Posting moves the stock (``adjust`` movements) and books its value at cost against
    the reason's account in one transaction, so the shelf and Persediaan never disagree. Never edited; a
    mistake is voided (stock back, entry reversed) and entered again."""
    POSTED, VOID = "posted", "void"
    STATUS_CHOICES = [(POSTED, "Dibukukan"), (VOID, "Dibatalkan")]
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    store = models.ForeignKey(Store, on_delete=models.PROTECT, related_name="stock_adjustments")
    warehouse = models.ForeignKey("catalog.Warehouse", on_delete=models.PROTECT, related_name="+")
    number = models.CharField(max_length=40)
    adjusted_on = models.DateField()
    reason = models.CharField(max_length=20)
    account_code = models.CharField(max_length=10)
    notes = models.CharField(max_length=300, blank=True)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=POSTED)
    value = models.DecimalField(max_digits=16, decimal_places=2, default=0)  # signed: minus = stock written off
    created_by = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    voided_by = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    voided_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-adjusted_on", "-created_at"]
        constraints = [models.UniqueConstraint(fields=["store", "number"], name="unique_stock_adjustment_number")]

    def __str__(self):
        return self.number

    @property
    def reason_label(self):
        from .stock_adjustments import REASONS
        return REASONS[self.reason].label if self.reason in REASONS else self.reason


class StockAdjustmentLine(models.Model):
    adjustment = models.ForeignKey(StockAdjustment, on_delete=models.CASCADE, related_name="lines")
    product = models.ForeignKey("catalog.Product", on_delete=models.PROTECT, related_name="+")
    variant = models.ForeignKey("catalog.ProductVariant", on_delete=models.PROTECT, null=True, blank=True,
        related_name="+")
    quantity = models.IntegerField()  # signed: plus = units added to the shelf, minus = taken off
    unit_cost = models.DecimalField(max_digits=14, decimal_places=2)
    value = models.DecimalField(max_digits=16, decimal_places=2)  # quantity × unit_cost, signed

    class Meta:
        ordering = ["id"]
        constraints = [models.CheckConstraint(condition=~models.Q(quantity=0), name="adjustment_line_not_zero")]

    @property
    def name(self):
        return f"{self.product.name} · {self.variant.name}" if self.variant_id else self.product.name


class PrepaidExpense(models.Model):
    """Biaya dibayar di muka: paid now, an expense over the months it covers (insurance, a year of rent,
    an annual software licence). Booked once as an asset (Biaya dibayar di muka / the account it was paid
    from), then one amortisation entry per month (expense / Biaya dibayar di muka) by the daily worker.
    The first month counts in full; the last month takes the rounding so the asset ends at zero."""
    ACTIVE, ENDED, CANCELLED = "active", "ended", "cancelled"
    store = models.ForeignKey(Store, on_delete=models.PROTECT, related_name="prepaid_expenses")
    name = models.CharField(max_length=160)
    start_date = models.DateField()
    months = models.PositiveIntegerField()
    total = models.DecimalField(max_digits=14, decimal_places=2)
    expense_code = models.CharField(max_length=10)
    paid_from = models.ForeignKey("Account", on_delete=models.PROTECT, related_name="+")
    status = models.CharField(max_length=10, default=ACTIVE)
    notes = models.CharField(max_length=300, blank=True)
    created_by = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-start_date", "-id"]


class JournalTemplate(models.Model):
    """A journal that is posted for you: an accrual at period end (optionally reversed on day one of the
    next period, so the real bill books normally), or a recurring journal (monthly rent allocation, a
    standing charge). Two-sided by design: debit one account, credit another, one amount. Each run posts
    ``("jtemplate", "<id>:<date>")`` once; the reversal posts ``("jtemplate_reversal", ...)``."""
    ACCRUAL, RECURRING = "accrual", "recurring"
    ONCE, MONTHLY, QUARTERLY, YEARLY = "once", "monthly", "quarterly", "yearly"
    FREQUENCIES = [(ONCE, "Sekali"), (MONTHLY, "Tiap bulan"), (QUARTERLY, "Tiap kuartal"), (YEARLY, "Tiap tahun")]
    store = models.ForeignKey(Store, on_delete=models.PROTECT, related_name="journal_templates")
    kind = models.CharField(max_length=10, default=ACCRUAL)
    name = models.CharField(max_length=160)
    debit_code = models.CharField(max_length=10)
    credit_code = models.CharField(max_length=10)
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    frequency = models.CharField(max_length=10, choices=FREQUENCIES, default=ONCE)
    next_run = models.DateField()
    end_on = models.DateField(null=True, blank=True)
    auto_reverse = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)
    last_run = models.DateField(null=True, blank=True)
    cost_center = models.ForeignKey("CostCenter", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    created_by = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name", "id"]


class Loan(models.Model):
    """Pinjaman bank: the money borrowed (Kas/bank / Utang bank & pinjaman) and its schedule. Each
    installment splits into principal and interest; paying one books Utang bank (principal), Beban bunga
    (interest) and Kas/bank. ``method`` is "annuity" (equal installments) or "flat" (interest on the
    original principal, equal principal)."""
    ACTIVE, PAID = "active", "paid"
    store = models.ForeignKey(Store, on_delete=models.PROTECT, related_name="loans")
    lender = models.CharField(max_length=160)
    principal = models.DecimalField(max_digits=14, decimal_places=2)
    annual_rate = models.DecimalField(max_digits=6, decimal_places=3)  # percent per year
    term_months = models.PositiveIntegerField()
    start_date = models.DateField()
    method = models.CharField(max_length=10, default="annuity")
    received_into = models.ForeignKey("Account", on_delete=models.PROTECT, related_name="+")
    status = models.CharField(max_length=10, default=ACTIVE)
    notes = models.CharField(max_length=300, blank=True)
    created_by = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-start_date", "-id"]


class LoanInstallment(models.Model):
    loan = models.ForeignKey(Loan, on_delete=models.CASCADE, related_name="installments")
    number = models.PositiveIntegerField()
    due_date = models.DateField()
    principal = models.DecimalField(max_digits=14, decimal_places=2)
    interest = models.DecimalField(max_digits=14, decimal_places=2)
    paid_on = models.DateField(null=True, blank=True)
    paid_from = models.ForeignKey("Account", on_delete=models.PROTECT, null=True, blank=True, related_name="+")

    class Meta:
        ordering = ["number"]
        constraints = [models.UniqueConstraint(fields=["loan", "number"], name="unique_loan_installment")]

    @property
    def amount(self):
        return self.principal + self.interest


class MarketplaceAdjustment(models.Model):
    """A charge or a claim between the company and a marketplace (or gateway) that is not in an imported payout:
    extra ongkir Shopee takes back, a shipping overcharge to be refunded, a compensation Shopee owes. It changes
    what the marketplace owes the company (Piutang marketplace, 1300) against the account chosen, and stays open
    until it is settled, either deducted from or added to a payout, or paid by transfer."""
    CHARGE, CLAIM = "charge", "claim"
    KINDS = [(CHARGE, "Potongan dari marketplace (kita yang menanggung)"),
        (CLAIM, "Klaim ke marketplace (marketplace yang membayar)")]
    store = models.ForeignKey(Store, on_delete=models.PROTECT, related_name="marketplace_adjustments")
    provider = models.CharField(max_length=40)
    kind = models.CharField(max_length=10, choices=KINDS)
    account = models.ForeignKey(Account, on_delete=models.PROTECT, related_name="+")
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    date = models.DateField()
    reference = models.CharField(max_length=120, blank=True,
        help_text="Nomor pesanan, nomor tiket, atau periode laporan marketplace.")
    description = models.CharField(max_length=300)
    voided = models.BooleanField(default=False)
    settled_on = models.DateField(null=True, blank=True)
    settled_bank = models.ForeignKey(BankAccount, on_delete=models.PROTECT, null=True, blank=True, related_name="+")
    settled_note = models.CharField(max_length=200, blank=True)
    created_by = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-date", "-id"]
        constraints = [models.CheckConstraint(condition=models.Q(amount__gt=0), name="marketplace_adjustment_positive")]

    @property
    def signed(self):
        """What it adds to the marketplace's debt to the company: a claim adds, a charge takes away."""
        return self.amount if self.kind == self.CLAIM else -self.amount

    @property
    def is_open(self):
        return not self.voided and self.settled_on is None

    def __str__(self):
        return f"{self.get_kind_display()} {self.provider} {self.amount}"


# ---------------------------------------------------------------------------
# Penggajian (accounting/payroll.py)
# ---------------------------------------------------------------------------

PTKP_STATUSES = [("TK/0", "TK/0"), ("TK/1", "TK/1"), ("TK/2", "TK/2"), ("TK/3", "TK/3"),
    ("K/0", "K/0"), ("K/1", "K/1"), ("K/2", "K/2"), ("K/3", "K/3")]


class Employee(models.Model):
    """A person on the payroll. PPh 21 is looked up in the TER tables (``accounting/pph21.py``) from the PTKP
    status; ``pph21_rate`` is only a manual override (empty: automatic)."""
    store = models.ForeignKey(Store, on_delete=models.CASCADE, related_name="employees")
    name = models.CharField(max_length=120)
    nik = models.CharField(max_length=16, blank=True)
    npwp = models.CharField(max_length=20, blank=True)
    ptkp_status = models.CharField(max_length=4, choices=PTKP_STATUSES, default="TK/0")
    position = models.CharField(max_length=80, blank=True)
    base_salary = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    allowance = models.DecimalField(max_digits=14, decimal_places=2, default=0)  # tunjangan tetap
    pph21_rate = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    bpjs = models.BooleanField(default=True)
    bank_name = models.CharField(max_length=60, blank=True)
    bank_account_number = models.CharField(max_length=40, blank=True)
    joined_on = models.DateField(null=True, blank=True)
    # Last working day. Its month is the employee's last tax period (masa pajak terakhir): PPh 21 is
    # recalculated over the year there, and later runs leave the employee out.
    left_on = models.DateField(null=True, blank=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name

    @property
    def ter_category(self):
        """TER category from the PTKP status (PP 58/2023): A, B or C."""
        return {"TK/0": "A", "TK/1": "A", "K/0": "A", "TK/2": "B", "TK/3": "B", "K/1": "B", "K/2": "B",
            "K/3": "C"}[self.ptkp_status]


class PayrollSettings(models.Model):
    """BPJS rates and wage caps for a store. The defaults are the 2025 rules; caps change yearly."""
    store = models.OneToOneField(Store, on_delete=models.CASCADE, related_name="payroll_settings")
    kes_company = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal(4))
    kes_employee = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal(1))
    kes_cap = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal(12_000_000))
    jht_company = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal("3.7"))
    jht_employee = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal(2))
    jkk = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal("0.24"))
    jkm = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal("0.3"))
    jp_company = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal(2))
    jp_employee = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal(1))
    jp_cap = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal(10_547_400))


class PayrollRun(models.Model):
    """One month's payroll: drafted, posted (Gaji & BPJS against Utang gaji, Utang BPJS, Utang PPh 21),
    then paid from a bank account. BPJS and PPh 21 are paid on their own."""
    DRAFT, POSTED, PAID, VOID = "draft", "posted", "paid", "void"
    STATUS = [(DRAFT, "Draf"), (POSTED, "Diposting"), (PAID, "Dibayar"), (VOID, "Dibatalkan")]
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    store = models.ForeignKey(Store, on_delete=models.PROTECT, related_name="payroll_runs")
    number = models.CharField(max_length=40, blank=True)
    period = models.DateField()  # first day of the month paid for
    status = models.CharField(max_length=8, choices=STATUS, default=DRAFT)
    approval_pending = models.BooleanField(default=False)
    posted_on = models.DateField(null=True, blank=True)
    paid_on = models.DateField(null=True, blank=True)
    paid_from = models.ForeignKey("BankAccount", on_delete=models.PROTECT, null=True, blank=True, related_name="+")
    bpjs_paid_on = models.DateField(null=True, blank=True)
    notes = models.CharField(max_length=200, blank=True)
    created_by = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-period", "-created_at"]
        constraints = [models.UniqueConstraint(fields=["store", "period"], condition=~models.Q(status="void"),
            name="one_live_payroll_per_month")]

    def __str__(self):
        return f"Penggajian {self.period:%m/%Y}"

    def _sum(self, field):
        return sum((getattr(line, field) for line in self.lines.all()), Decimal(0))

    @property
    def gross(self):
        return self._sum("gross")

    @property
    def net(self):
        return self._sum("net")

    @property
    def pph21(self):
        return self._sum("pph21")

    @property
    def bpjs_employee(self):
        return self._sum("bpjs_employee")

    @property
    def bpjs_company(self):
        return self._sum("bpjs_company")

    @property
    def bpjs_total(self):
        return self.bpjs_employee + self.bpjs_company


class PayrollLine(models.Model):
    """One employee in one payroll run. Amounts are worked out by ``payroll.compute_line``."""
    run = models.ForeignKey(PayrollRun, on_delete=models.CASCADE, related_name="lines")
    employee = models.ForeignKey(Employee, on_delete=models.PROTECT, related_name="payroll_lines")
    salary = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    allowance = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    extra = models.DecimalField(max_digits=14, decimal_places=2, default=0)  # lembur, bonus, THR
    bpjs_employee = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    bpjs_company = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    bpjs_taxable = models.DecimalField(max_digits=14, decimal_places=2, default=0)  # JKK + JKM + Kesehatan (perusahaan)
    pph21_manual = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)  # override of TER
    pph21_method = models.CharField(max_length=8, default="ter")  # ter | manual | annual (December)
    pph21_rate = models.DecimalField(max_digits=5, decimal_places=2, default=0)  # the rate applied
    pph21_base = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    pension_employee = models.DecimalField(max_digits=14, decimal_places=2, default=0)  # JHT + JP (deductible)
    pph21 = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    net = models.DecimalField(max_digits=14, decimal_places=2, default=0)

    class Meta:
        ordering = ["employee__name"]
        constraints = [models.UniqueConstraint(fields=["run", "employee"], name="one_line_per_employee")]

    @property
    def gross(self):
        return self.salary + self.allowance + self.extra


class ReorderRule(models.Model):
    """Aturan stok minimum (Odoo's reordering rule): when the forecast of a product or variant, for the whole
    store or one warehouse, falls below ``minimum``, Usulan pembelian proposes ordering up to ``maximum``, in
    multiples of ``multiple``, from ``supplier``. See ``accounting/reordering.py``."""
    store = models.ForeignKey(Store, on_delete=models.CASCADE, related_name="reorder_rules")
    product = models.ForeignKey("catalog.Product", on_delete=models.CASCADE, related_name="+")
    variant = models.ForeignKey("catalog.ProductVariant", on_delete=models.CASCADE, null=True, blank=True,
        related_name="+")
    warehouse = models.ForeignKey("catalog.Warehouse", on_delete=models.CASCADE, null=True, blank=True,
        related_name="+")
    minimum = models.PositiveIntegerField()
    maximum = models.PositiveIntegerField()
    multiple = models.PositiveIntegerField(default=1)
    supplier = models.ForeignKey(Supplier, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    lead_days = models.PositiveSmallIntegerField(default=0)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["product__name", "id"]
        constraints = [
            models.CheckConstraint(condition=models.Q(maximum__gte=models.F("minimum")), name="reorder_max_gte_min"),
            models.CheckConstraint(condition=models.Q(multiple__gte=1), name="reorder_multiple_positive"),
        ]

    @property
    def label(self):
        return f"{self.product.name} / {self.variant.name}" if self.variant_id else self.product.name

    @property
    def sku(self):
        return self.variant.sku if self.variant_id else self.product.sku


class LandedCost(models.Model):
    """Biaya perolehan (landed cost): a freight, duty or handling bill (category 1460) spread over the goods
    receipts it belongs to, by value or by quantity. Units still held take their share into Persediaan and the
    moving-average cost; units already sold take it as HPP. See ``accounting/landed_costs.py``."""
    BY_VALUE, BY_QUANTITY = "value", "quantity"
    METHODS = [(BY_VALUE, "Menurut nilai barang"), (BY_QUANTITY, "Menurut jumlah unit")]
    POSTED, VOID = "posted", "void"
    STATUS_CHOICES = [(POSTED, "Dibukukan"), (VOID, "Dibatalkan")]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    store = models.ForeignKey(Store, on_delete=models.PROTECT, related_name="landed_costs")
    number = models.CharField(max_length=40)
    date = models.DateField()
    bill = models.ForeignKey(Bill, on_delete=models.PROTECT, related_name="landed_costs")
    receipts = models.ManyToManyField(GoodsReceipt, related_name="landed_costs")
    method = models.CharField(max_length=10, choices=METHODS, default=BY_VALUE)
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    to_stock = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    to_cogs = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=POSTED)
    notes = models.TextField(blank=True)
    created_by = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-date", "-number"]
        constraints = [models.UniqueConstraint(fields=["store", "number"], name="unique_landed_cost_number")]

    def __str__(self):
        return self.number


class LandedCostLine(models.Model):
    landed_cost = models.ForeignKey(LandedCost, on_delete=models.CASCADE, related_name="lines")
    receipt_line = models.ForeignKey(GoodsReceiptLine, on_delete=models.PROTECT, related_name="+")
    product = models.ForeignKey("catalog.Product", on_delete=models.PROTECT, related_name="+")
    variant = models.ForeignKey("catalog.ProductVariant", on_delete=models.PROTECT, null=True, blank=True,
        related_name="+")
    quantity = models.PositiveIntegerField()        # received on that line
    held = models.PositiveIntegerField(default=0)  # of those, still held when allocated (shelf + mitra)
    share = models.DecimalField(max_digits=14, decimal_places=2)
    to_stock = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    to_cogs = models.DecimalField(max_digits=14, decimal_places=2, default=0)

    class Meta:
        ordering = ["id"]


class TrialBalanceImport(models.Model):
    """An old system's trial balance (Accurate's Neraca Saldo) on the cut-off date, kept while its accounts are
    mapped, then posted as the Saldo awal entry (``accounting/trial_balance.py``). One per store; uploading again
    replaces it until it is posted."""
    store = models.OneToOneField(Store, on_delete=models.CASCADE, related_name="trial_balance_import")
    date = models.DateField()
    source = models.CharField(max_length=40, default="accurate")
    file_name = models.CharField(max_length=200, blank=True)
    uploaded_by = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    uploaded_at = models.DateTimeField(auto_now=True)
    posted_at = models.DateTimeField(null=True, blank=True)


class TrialBalanceRow(models.Model):
    """One account of the imported trial balance. ``balance`` is signed, debit positive. ``target`` is where it
    goes: ``a<account id>``, ``bank`` / ``cash`` (a new Kas & bank account), or ``new`` (a new ledger account
    named like the old one); ``account`` is filled once posted."""
    trial_balance = models.ForeignKey(TrialBalanceImport, on_delete=models.CASCADE, related_name="rows")
    position = models.PositiveIntegerField(default=0)
    code = models.CharField(max_length=60)
    name = models.CharField(max_length=200)
    kind = models.CharField(max_length=80, blank=True)
    balance = models.DecimalField(max_digits=16, decimal_places=2)
    target = models.CharField(max_length=20, blank=True)
    account = models.ForeignKey(Account, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")

    class Meta:
        ordering = ["position"]


class CashCategory(models.Model):
    """What a category in an imported cash book means: "Gaji" money out → 6200, "Modal" money in → 3100. Chosen once
    on Impor buku kas and remembered per company (``accounting/cash_import.py``)."""
    store = models.ForeignKey(Store, on_delete=models.CASCADE, related_name="cash_categories")
    key = models.CharField(max_length=90)          # "<in|out>:<category in lower case>"
    direction = models.CharField(max_length=3)
    category = models.CharField(max_length=80)
    account = models.ForeignKey(Account, on_delete=models.CASCADE, related_name="+")

    class Meta:
        ordering = ["direction", "category"]
        constraints = [models.UniqueConstraint(fields=["store", "key"], name="unique_cash_category")]


class BupotSettings(models.Model):
    """What Coretax e-Bupot needs that the books do not hold: the Kode Objek Pajak per kind of withholding (one
    company's PPh 23 "jasa" is a different object than another's) and the company's NITKU. See ``tax/ebupot.py``."""
    store = models.OneToOneField(Store, on_delete=models.CASCADE, related_name="bupot_settings")
    codes = models.JSONField(default=dict, blank=True)     # {"pph23_jasa": "24-104-xx", ...}
    nitku = models.CharField(max_length=22, blank=True)     # empty: NPWP + 000000
    updated_at = models.DateTimeField(auto_now=True)


class FxRevaluation(models.Model):
    """Month-end revaluation of an open foreign-currency bill or sales invoice at the closing rate (unrealised selisih
    kurs), booked ``("fx_revalue", id)`` on ``date`` and reversed the next day, so the document's own figures never
    change. Exactly one of ``bill`` / ``invoice`` is set."""
    store = models.ForeignKey(Store, on_delete=models.CASCADE, related_name="fx_revaluations")
    bill = models.ForeignKey(Bill, on_delete=models.PROTECT, related_name="revaluations", null=True, blank=True)
    invoice = models.ForeignKey("tax.Invoice", on_delete=models.PROTECT, related_name="revaluations", null=True,
        blank=True)
    date = models.DateField()
    currency = models.CharField(max_length=3)
    rate = models.DecimalField(max_digits=18, decimal_places=6)
    foreign_open = models.DecimalField(max_digits=16, decimal_places=2)
    amount = models.DecimalField(max_digits=14, decimal_places=2)   # the balance up > 0 (bill: loss, invoice: gain)
    created_by = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-date", "bill"]
        constraints = [models.UniqueConstraint(fields=["bill", "date"], name="one_fx_revaluation_per_bill_day"),
            models.UniqueConstraint(fields=["invoice", "date"], name="one_fx_revaluation_per_invoice_day")]


class BankFeed(models.Model):
    """Mutasi otomatis: a bank account linked through a bank-data provider (Brick) so its statement lines arrive by
    themselves (``accounting/bank_feeds.py``). The user's token is stored encrypted and never shown."""
    CONNECTED, ERROR, DISCONNECTED = "connected", "error", "disconnected"
    STATUSES = [(CONNECTED, "Terhubung"), (ERROR, "Gagal sinkron"), (DISCONNECTED, "Diputus")]
    store = models.ForeignKey(Store, on_delete=models.CASCADE, related_name="bank_feeds")
    bank_account = models.OneToOneField("BankAccount", on_delete=models.CASCADE, related_name="feed")
    provider = models.CharField(max_length=20, default="brick")
    encrypted_token = models.TextField(blank=True)
    status = models.CharField(max_length=14, choices=STATUSES, default=CONNECTED)
    last_synced_at = models.DateTimeField(null=True, blank=True)
    synced_through = models.DateField(null=True, blank=True)
    last_added = models.PositiveIntegerField(default=0)
    last_error = models.CharField(max_length=300, blank=True)
    connected_by = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    @property
    def token(self):
        from apps.integrations.secrets import decrypt
        return decrypt(self.encrypted_token)

    @token.setter
    def token(self, value):
        from apps.integrations.secrets import encrypt
        self.encrypted_token = encrypt(value)


@deconstructible
class ScanPath:
    def __call__(self, instance, filename):
        safe = "".join(c for c in filename if c.isalnum() or c in "._- ")[:120] or "dokumen"
        return f"scans/{instance.store.slug}/{uuid.uuid4().hex}/{safe}"


class DocumentScan(models.Model):
    """A supplier invoice or receipt read by OCR (``accounting/document_reader.py``): the file, what the provider
    read, the credits it took, and the bill made from it. Stored privately like attachments."""
    STATUS = [("done", "Terbaca"), ("failed", "Gagal dibaca"), ("billed", "Sudah jadi tagihan")]
    SOURCES = [("web", "Halaman"), ("api", "API")]
    store = models.ForeignKey(Store, on_delete=models.CASCADE, related_name="document_scans")
    file = models.FileField(upload_to=ScanPath(), storage=private_storage_callable)
    name = models.CharField(max_length=160)
    sha256 = models.CharField(max_length=64, db_index=True)
    pages = models.PositiveSmallIntegerField(default=1)
    credits = models.PositiveSmallIntegerField(default=0)
    status = models.CharField(max_length=10, choices=STATUS, default="done")
    source = models.CharField(max_length=5, choices=SOURCES, default="web")
    engine = models.CharField(max_length=30, blank=True)
    result = models.JSONField(default=dict, blank=True)
    error = models.CharField(max_length=300, blank=True)
    bill = models.ForeignKey("Bill", on_delete=models.SET_NULL, null=True, blank=True, related_name="scans")
    created_by = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["store", "sha256"])]

    def __str__(self):
        return self.name


class ScanLineMemory(models.Model):
    """What a supplier's invoice line turned out to be: the line's text (``customer_match.text_key``) as one
    supplier writes it, and the catalog item a person picked for it on the review form. The next invoice from
    that supplier fills the SKU from here (``document_reader.suggest``)."""
    store = models.ForeignKey(Store, on_delete=models.CASCADE, related_name="+")
    supplier = models.ForeignKey(Supplier, on_delete=models.CASCADE, related_name="scan_memories")
    text_key = models.CharField(max_length=200)
    product = models.ForeignKey("catalog.Product", on_delete=models.CASCADE, related_name="+")
    variant = models.ForeignKey("catalog.ProductVariant", on_delete=models.CASCADE, null=True, blank=True,
        related_name="+")
    uses = models.PositiveIntegerField(default=1)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["supplier", "text_key"], name="unique_scan_memory")]

    def __str__(self):
        return self.text_key


class GroupMember(models.Model):
    """Who owns a company of an Organization, and for how much: what the consolidated statements need
    (``consolidation.py``). A company without a row is owned directly by the group's owner for 100%. The person types
    the share and the price; the system never guesses them."""
    GOODWILL, EQUITY = "goodwill", "equity"
    DIFFERENCES = [(GOODWILL, "Goodwill"), (EQUITY, "Ekuitas (transaksi entitas sepengendali)")]
    store = models.OneToOneField(Store, on_delete=models.CASCADE, related_name="group_member")
    parent = models.ForeignKey(Store, on_delete=models.PROTECT, null=True, blank=True, related_name="subsidiaries")
    percent = models.DecimalField(max_digits=7, decimal_places=4, default=100)
    # Owned from the end of this day: profit counts from the next day on.
    since = models.DateField(null=True, blank=True)
    cost = models.DecimalField(max_digits=16, decimal_places=2, default=0)       # what the parent paid (its 1650)
    # Net assets of the company on ``since``; empty: read from its own books on that day.
    equity_at_since = models.DecimalField(max_digits=16, decimal_places=2, null=True, blank=True)
    difference = models.CharField(max_length=10, choices=DIFFERENCES, default=GOODWILL)
    updated_by = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.CheckConstraint(condition=models.Q(percent__gt=0) & models.Q(percent__lte=100),
            name="group_member_percent")]

    def __str__(self):
        return f"{self.store} {self.percent}%"


class IntercompanyEntry(models.Model):
    """One transaction between two companies of an Organization that moves no goods (a loan, a repayment, a cost paid
    for the other, a service charged, capital, a dividend): one document, one entry in each company's books
    (``intercompany_entries.py``). ``from_store`` is the one that gives. Never edited; a mistake is voided."""
    LOAN, REPAY, COST, SERVICE, CAPITAL, DIVIDEND = "loan", "repay", "cost", "service", "capital", "dividend"
    KINDS = [(LOAN, "Pinjaman uang"), (REPAY, "Pelunasan utang"), (COST, "Biaya ditalangi"),
        (SERVICE, "Jasa / bunga ditagihkan"), (CAPITAL, "Setoran modal"), (DIVIDEND, "Dividen")]
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey("shops.Organization", on_delete=models.PROTECT, related_name="+")
    kind = models.CharField(max_length=10, choices=KINDS)
    number = models.CharField(max_length=30)
    from_store = models.ForeignKey(Store, on_delete=models.PROTECT, related_name="ic_entries_out")
    to_store = models.ForeignKey(Store, on_delete=models.PROTECT, related_name="ic_entries_in")
    entry_date = models.DateField()
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    description = models.CharField(max_length=200)
    from_code = models.CharField(max_length=10)      # the account of each side that is not 1260 / 2360 / ...
    to_code = models.CharField(max_length=10)
    created_by = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    voided_at = models.DateTimeField(null=True, blank=True)
    voided_by = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    void_reason = models.CharField(max_length=300, blank=True)

    class Meta:
        ordering = ["-entry_date", "-created_at"]
        constraints = [models.CheckConstraint(condition=~models.Q(from_store=models.F("to_store")),
            name="ic_entry_two_companies"), models.CheckConstraint(condition=models.Q(amount__gt=0),
            name="ic_entry_positive")]

    def __str__(self):
        return self.number
