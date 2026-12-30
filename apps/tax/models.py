import uuid
from decimal import Decimal

from django.core.validators import FileExtensionValidator
from django.db import models
from django.utils.functional import cached_property

from apps.orders.models import Order
from apps.shops.models import Store, hex_color
from apps.shops.uploads import StoreUploadPath


class TaxProfile(models.Model):
    """Who the seller is to the tax office. Drives the invoice header and the monthly report."""
    TAXPAYER_TYPES = [("individual", "Orang pribadi"), ("company", "Badan usaha (PT/CV/koperasi)")]
    PPH_REGIMES = [("umkm_final", "PPh Final UMKM 0,5% (PP 55/2022)"),
        ("normal", "Tarif umum (pembukuan)")]
    store = models.OneToOneField(Store, on_delete=models.CASCADE, related_name="tax_profile")
    legal_name = models.CharField(max_length=160, blank=True,
        help_text="Nama sesuai NPWP. Kosongkan untuk memakai nama toko.")
    npwp = models.CharField(max_length=16, blank=True,
        help_text="NPWP 16 digit (orang pribadi: NIK). NPWP lama 15 digit otomatis diawali 0.")
    address = models.TextField(blank=True, help_text="Alamat sesuai NPWP, dicetak di invoice.")
    taxpayer_type = models.CharField(max_length=20, choices=TAXPAYER_TYPES, default="individual")
    pph_regime = models.CharField(max_length=20, choices=PPH_REGIMES, default="umkm_final")
    is_pkp = models.BooleanField(default=False, verbose_name="Pengusaha Kena Pajak (PKP)",
        help_text="Hanya PKP yang boleh memungut PPN dan menerbitkan Faktur Pajak.")
    invoice_prefix = models.SlugField(max_length=12, default="INV",
        help_text="Awalan nomor invoice, misalnya INV menjadi INV/2026/000001.")
    # How the seller's documents look: invoice, surat tagihan, surat jalan, quote, credit note.
    invoice_logo = models.FileField(upload_to=StoreUploadPath("invoice"), blank=True,
        validators=[FileExtensionValidator(["png", "jpg", "jpeg", "webp"])],
        help_text="Logo di invoice dan surat tagihan. Kosongkan untuk memakai logo toko.")
    invoice_accent = models.CharField(max_length=7, default="#1a66d9", validators=[hex_color],
        help_text="Warna judul dan tabel di invoice.")
    invoice_show_name = models.BooleanField(default=True,
        help_text="Matikan jika logo sudah memuat nama usaha.")
    invoice_footer = models.TextField(blank=True, max_length=600,
        help_text="Dicetak di bawah invoice: rekening, syarat pembayaran, ucapan terima kasih.")

    def __str__(self):
        return f"Profil pajak {self.store}"


class InvoiceSequence(models.Model):
    """The last number issued per store and year, locked while issuing so numbers have no gaps."""
    store = models.ForeignKey(Store, on_delete=models.CASCADE, related_name="invoice_sequences")
    year = models.PositiveSmallIntegerField()
    last_number = models.PositiveIntegerField(default=0)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["store", "year"],
            name="unique_invoice_sequence")]


class Invoice(models.Model):
    """The sales invoice of a paid order. Seller and buyer details are copied at issue time so a
    later profile change never rewrites an invoice already sent."""
    STATUS_DRAFT   = "draft"
    STATUS_ISSUED  = "issued"
    STATUS_PAID    = "paid"
    STATUS_PARTIAL = "partial"
    STATUS_OVERDUE = "overdue"
    STATUS_VOID    = "void"
    STATUS_CHOICES = [
        (STATUS_DRAFT,   "Draft"),
        (STATUS_ISSUED,  "Belum Dibayar"),
        (STATUS_PAID,    "Lunas"),
        (STATUS_PARTIAL, "Bayar Sebagian"),
        (STATUS_OVERDUE, "Jatuh Tempo"),
        (STATUS_VOID,    "Dibatalkan"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    store = models.ForeignKey(Store, on_delete=models.PROTECT, related_name="invoices")
    order = models.OneToOneField(Order, on_delete=models.PROTECT, related_name="invoice")
    number = models.CharField(max_length=40)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=STATUS_ISSUED)
    issued_on = models.DateField()
    due_date = models.DateField(null=True, blank=True)
    seller_name = models.CharField(max_length=160)
    seller_npwp = models.CharField(max_length=16, blank=True)
    seller_address = models.TextField(blank=True)
    seller_is_pkp = models.BooleanField(default=False)
    buyer_name = models.CharField(max_length=160)
    buyer_address = models.TextField(blank=True)
    buyer_npwp = models.CharField(max_length=16, blank=True)
    subtotal = models.DecimalField(max_digits=14, decimal_places=2)
    discount = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    tax_base = models.DecimalField(max_digits=14, decimal_places=2)  # DPP
    tax_rate = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    tax = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    shipping = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    other_charges = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    total = models.DecimalField(max_digits=14, decimal_places=2)
    notes = models.TextField(blank=True)
    # Sharing: a secret link the buyer opens without logging in, and when it was sent / opened.
    public_token = models.CharField(max_length=40, blank=True, db_index=True)
    sent_at = models.DateTimeField(null=True, blank=True)
    viewed_at = models.DateTimeField(null=True, blank=True)
    # The buyer pressed "Saya sudah transfer" on the public page: the seller checks the bank.
    transfer_claimed_at = models.DateTimeField(null=True, blank=True)
    transfer_claim_note = models.CharField(max_length=300, blank=True)
    # Made from surat jalan of a sales order: stock already left and its cost sits in 1410, so this
    # invoice books HPP against 1410, takes no stock, and returns none when voided.
    from_deliveries = models.BooleanField(default=False)
    # Cash rounding given (negative) or taken (positive) at the register; part of ``total`` and booked
    # to Pembulatan penjualan (4950), never to Penjualan.
    rounding = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    # The outlet or branch this sale counts for; its journal entries carry it.
    cost_center = models.ForeignKey("accounting.CostCenter", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="invoices")
    sales_order = models.ForeignKey("SalesOrder", on_delete=models.SET_NULL, null=True, blank=True, related_name="invoices")
    # The location the goods were sold from ("Jual dari gudang", a register's outlet); empty: the store's
    # locations in priority order. An edit takes the new goods from the same place.
    warehouse = models.ForeignKey("catalog.Warehouse", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="+")
    # The prices were typed with PPN in them ("Harga sudah termasuk PPN"): the edit form shows them that
    # way again and backs PPN out once more, so an edit keeps the total the seller typed.
    prices_include_tax = models.BooleanField(default=False)
    # Syarat bayar cepat "2/10 n/30": pay in full within ``early_pay_days`` of the invoice date and the buyer may take
    # ``early_pay_percent`` off what is still due. Applied on request as a "Diskon bayar cepat" credit note
    # (tax/early_pay.py), so PPN comes down with it; nothing is booked by the terms themselves.
    early_pay_percent = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    early_pay_days = models.PositiveSmallIntegerField(null=True, blank=True)
    # A sale in a foreign currency (``tax/foreign_sales.py``): every amount above stays in the book currency at
    # ``fx_rate`` (book currency per 1 unit on the invoice date), so reports, aging, PPN and HPP read them unchanged;
    # ``foreign_total`` is what the buyer is asked in ``currency``. Empty currency = the book currency.
    currency = models.CharField(max_length=3, blank=True)
    fx_rate = models.DecimalField(max_digits=18, decimal_places=6, null=True, blank=True)
    foreign_total = models.DecimalField(max_digits=16, decimal_places=2, null=True, blank=True)
    # Ekspor barang / jasa: PPN 0% (UU PPN Pasal 7(2)), reported through the PEB, not a faktur keluaran.
    is_export = models.BooleanField(default=False)
    # Penjual: who the sale counts for (commission, sales per salesperson). Attribution only: it moves no money,
    # so it may change after the amounts lock (tax/salespeople.py).
    salesperson = models.ForeignKey("Salesperson", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="invoices")
    # Made by Impor penjualan dari Excel: a digest of the rows it came from. The same No. Pesanan uploaded again
    # with the same rows is left alone; with other rows (buyer, items, date...) the invoice is replaced
    # (tax/invoice_batch.py). Empty for every other invoice.
    import_fingerprint = models.CharField(max_length=40, blank=True, default="")
    # The invoice that took this one's place when its No. Pesanan was uploaded again with other rows. This one is
    # void; the money it had (a marketplace payment) moved to the replacement.
    replaced_by = models.ForeignKey("self", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="replaced")
    # Who cancelled it, when and why (``tax/invoice_rules.void_by_person``); empty for older voids and automatic ones.
    voided_at = models.DateTimeField(null=True, blank=True)
    voided_by = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    void_reason = models.CharField(max_length=300, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-issued_on", "-number"]
        constraints = [models.UniqueConstraint(fields=["store", "number"],
            name="unique_store_invoice_number")]

    @property
    def early_pay_label(self):
        """"2/10 n/30" for buyer documents, "" without early-payment terms."""
        from . import early_pay
        return early_pay.label(self)

    @property
    def early_pay_percent_shown(self):
        """The early-payment percent as a buyer reads it: "2", "2,5" (never "2.00")."""
        percent = self.early_pay_percent or 0
        return f"{percent.normalize():f}".replace(".", ",") if percent else "0"

    @property
    def early_pay_until(self):
        """The last day the early-payment discount applies, or None without early-payment terms."""
        from . import early_pay
        return early_pay.deadline(self) if self.early_pay_label else None

    def __str__(self):
        return self.number

    @property
    def order_number(self):
        """The buyer's own order number: the marketplace's (from an import) or the reference typed or pasted
        with the sale. Empty when the sale has none."""
        order = self.order
        number = order.order_number_shown
        if not number:
            channel_order = getattr(order, "channel_order", None) if order.pk else None
            number = channel_order.external_order_id if channel_order else ""
        return number

    @cached_property
    def _buyer_address(self):
        """(address to print, True when a marketplace hid part of it)."""
        raw = (self.buyer_address or "").strip()
        parts = [part.strip() for part in raw.split(",")]
        kept = [part for part in parts if part and "*" not in part and part != "-"]
        masked = "*" in raw
        if kept and kept[-1].upper() == "ID" and len(kept) > 1:
            kept = kept[:-1]   # the country code Shopee appends
        if not kept and self.order_id:
            order = self.order
            kept = [p for p in (order.district, order.city, order.province) if p and "*" not in p]
            channel_order = getattr(order, "channel_order", None)
            buyer = channel_order.buyer if channel_order else None
            if not kept and buyer:
                kept = [p for p in (buyer.city, buyer.province) if p and "*" not in p]
        return ", ".join(kept), masked

    @property
    def buyer_address_shown(self):
        """The buyer's address without the parts a marketplace masked (``******``), else their city and
        province from the import."""
        return self._buyer_address[0]

    @property
    def buyer_address_masked(self):
        return self._buyer_address[1]

    @property
    def seller_address_shown(self):
        """The company address printed on this invoice: the one it was issued with, else today's (an invoice
        issued before the company filled in its address still shows where the seller is)."""
        if self.seller_address.strip():
            return self.seller_address
        try:
            return self.store.tax_profile.address
        except TaxProfile.DoesNotExist:
            return ""

    @property
    def amount_paid(self):
        return sum(p.amount for p in self.payments.all())

    @property
    def credited(self):
        """Nota kredit that reduced what the buyer owes on this invoice."""
        return sum((note.applied for note in self.credit_notes.all()
            if note.status != CreditNote.STATUS_VOID), Decimal(0))

    @property
    def fully_returned(self):
        """Settled by credit notes alone (everything came back), with no money received: shown as "Diretur",
        never as "Lunas"."""
        return (self.status == self.STATUS_PAID and self.credited >= self.total
            and not any(p.method != "writeoff" for p in self.payments.all())
            and not self.exchanges_out.all())

    @property
    def exchange_state(self):
        """"Ditukar", "Sebagian ditukar" or "" (see tax/exchanges.py)."""
        from .exchanges import exchange_state
        return exchange_state(self)

    @property
    def is_settled(self):
        """Nothing left to ask the buyer for. An invoice issued for an order already paid (the gateway, a marketplace)
        is ``paid`` without payment rows of its own, so its status counts before the arithmetic."""
        return self.status == self.STATUS_PAID or (self.status != self.STATUS_VOID and self.amount_due <= 0)

    @property
    def written_off(self):
        """The part given up as a bad debt (tax/writeoff.py): it closes the balance but no money came in."""
        return sum((p.amount for p in self.payments.all() if p.method == "writeoff"), Decimal(0))

    @property
    def paid_shown(self):
        """"Sudah dibayar" on the sheet: money only. An order paid through the gateway or a marketplace has no payment
        rows (posting.status_for), so what its status says was paid is shown and the rows still add up."""
        if self.status == self.STATUS_PAID and not self.payments.all():
            return max(self.total - self.credited, Decimal(0))
        return self.amount_paid - self.written_off

    @property
    def is_late(self):
        """Past its due date today, whether or not the daily run has marked it yet."""
        from django.utils import timezone
        return bool(self.due_date and self.due_date < timezone.localdate() and not self.is_settled
            and self.status not in (self.STATUS_VOID, self.STATUS_DRAFT))

    @property
    def paper_stamp(self):
        """The ink stamp on the sheet, or "" while the invoice is open. LUNAS only when money was received."""
        if self.status == self.STATUS_VOID:
            return "DIBATALKAN"
        if self.status == self.STATUS_DRAFT:
            return ""
        if self.exchange_state == "Ditukar":
            return "DITUKAR"
        if self.fully_returned:
            return "DIRETUR"
        return "LUNAS" if self.is_settled and (self.paid_shown or not self.written_off) else ""

    @property
    def paper_status(self):
        """The one word for the buyer on every copy of the invoice (staff page, PDF, link, print page)."""
        if self.status in (self.STATUS_VOID, self.STATUS_DRAFT):
            return self.get_status_display()
        stamp, state = self.paper_stamp, self.exchange_state
        if stamp in ("DITUKAR", "DIRETUR"):
            return stamp.capitalize()
        if self.is_settled:
            word = "Lunas" if stamp else "Dihapuskan"
        else:
            word = "Dibayar sebagian" if self.paid_shown else "Belum lunas"
            word += " (lewat jatuh tempo)" if self.is_late else ""
        return f"{word} · {state}" if state else word

    @property
    def has_line_discount(self):
        """True when any line carries its own discount: documents then show a Diskon column."""
        return any(item.discount for item in self.items.all())

    @property
    def amount_due(self):
        return max(self.total - self.amount_paid - self.credited, Decimal(0))


class InvoiceItem(models.Model):
    """One line on a sales invoice, copied from OrderItem at issue time."""
    invoice = models.ForeignKey(Invoice, on_delete=models.CASCADE, related_name="items")
    product = models.ForeignKey("catalog.Product", on_delete=models.SET_NULL,
        null=True, blank=True, related_name="+")
    # The size or colour sold; its stock and cost are the variant's, ``product`` is its parent.
    variant = models.ForeignKey("catalog.ProductVariant", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="+")
    description = models.CharField(max_length=200)
    sku = models.CharField(max_length=60, blank=True)
    dimension =models.CharField(max_length=60, blank=True, help_text="Ukuran/dimensi, mis. 100×200cm")
    unit = models.CharField(max_length=20, blank=True, help_text="Satuan, mis. pcs, box, kg, jam")
    # Base units in one ``unit`` (a dus of 12 pcs: 12). Stock moves quantity × unit_factor base units.
    unit_factor = models.PositiveIntegerField(default=1)
    note = models.CharField(max_length=300, blank=True, help_text="Keterangan tambahan di bawah nama barang")
    quantity = models.DecimalField(max_digits=10, decimal_places=2)
    unit_price = models.DecimalField(max_digits=14, decimal_places=2)
    discount = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    line_total = models.DecimalField(max_digits=14, decimal_places=2)
    foreign_unit_price = models.DecimalField(max_digits=16, decimal_places=4, null=True, blank=True)
    # The lot chosen by hand for a lot-tracked item (``orders/lots.py``); empty: drawn soonest-expiry first.
    lot = models.ForeignKey("orders.StockLot", on_delete=models.PROTECT, null=True, blank=True, related_name="+")

    class Meta:
        ordering = ["id"]

    @property
    def lot_label(self):
        """"Lot L2401 · exp 31/12/2026" for a line sold from a chosen lot, else ""."""
        if not self.lot_id:
            return ""
        lot = self.lot
        return f"Lot {lot.code} · exp {lot.expiry_date:%d/%m/%Y}" if lot.expiry_date else f"Lot {lot.code}"

    @property
    def photo_url(self):
        """The line's picture: the varian's photo for a size, else the product's first photo."""
        if self.variant_id and self.variant and self.variant.group_id and self.variant.group.image:
            return self.variant.group.image.url
        if self.product_id and self.product:
            first = self.product.images.first()
            return first.image_url if first else ""
        return ""

    def __str__(self):
        return f"{self.description} ×{self.quantity}"


class InvoicePayment(models.Model):
    """A payment applied against an invoice (full or partial)."""
    METHOD_CASH       = "cash"
    METHOD_TRANSFER   = "transfer"
    METHOD_QRIS       = "qris"
    METHOD_COD        = "cod"
    METHOD_MARKETPLACE = "marketplace"
    METHOD_CREDIT     = "credit"
    METHOD_OTHER      = "other"
    # Taken at a register: the acquirer holds the money until it settles to the bank, so these wait in
    # Piutang EDC / QRIS (1210) whatever bank account is named.
    METHOD_EDC        = "edc"
    METHOD_QRIS_POS   = "qris_pos"
    # Not money: the balance given up as a bad debt (tax/writeoff.py).
    METHOD_WRITEOFF   = "writeoff"
    # Paid by the buyer from the invoice link through the company's own gateway (tax/online_pay.py).
    METHOD_ONLINE     = "online"
    CLEARING_METHODS  = {METHOD_EDC, METHOD_QRIS_POS}
    METHOD_CHOICES = [
        (METHOD_CASH,        "Tunai"),
        (METHOD_TRANSFER,    "Transfer Bank"),
        (METHOD_QRIS,        "QRIS"),
        (METHOD_COD,         "COD"),
        (METHOD_MARKETPLACE, "Marketplace"),
        (METHOD_CREDIT,      "Kredit pelanggan"),
        (METHOD_OTHER,       "Lainnya"),
        (METHOD_EDC,         "Kartu debit/kredit (EDC)"),
        (METHOD_QRIS_POS,    "QRIS kasir"),
        (METHOD_WRITEOFF,    "Hapus piutang"),
        (METHOD_ONLINE,      "Pembayaran online"),
    ]

    invoice = models.ForeignKey(Invoice, on_delete=models.CASCADE, related_name="payments")
    # Which of the store's money accounts received it (the main cash account when empty).
    bank_account = models.ForeignKey("accounting.BankAccount", on_delete=models.PROTECT,
        null=True, blank=True, related_name="+")
    # One transfer that paid several invoices is a receipt; each invoice gets its share.
    receipt = models.ForeignKey("CustomerReceipt", on_delete=models.PROTECT, null=True,
        blank=True, related_name="allocations")
    paid_on = models.DateField()
    # What this payment settles of the invoice. Money received is amount - withheld.
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    # PPh the buyer held back and pays to the tax office for us (PPh 23 on services, 4(2) on rent). We hold
    # a bukti potong instead of the cash; it books to PPh dibayar di muka, not to the bank.
    withheld = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    # Paid from a taxed uang muka: the PPN already charged on it comes off PPN keluaran with this payment.
    vat_settled = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    # A payment on a foreign-currency invoice (``tax/foreign_sales.py``): ``foreign_amount`` arrived at ``fx_rate``;
    # ``amount`` is the part of the invoice (book currency, at the invoice's rate) it settles, and ``fx_difference`` is
    # what the bank got above that (gain > 0, loss < 0), booked to 7300 / 8300 in the payment's entry.
    foreign_amount = models.DecimalField(max_digits=16, decimal_places=2, null=True, blank=True)
    fx_rate = models.DecimalField(max_digits=18, decimal_places=6, null=True, blank=True)
    fx_difference = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    method = models.CharField(max_length=20, choices=METHOD_CHOICES, default=METHOD_TRANSFER)
    reference = models.CharField(max_length=120, blank=True,
        help_text="Nomor referensi/bukti transfer atau kode transaksi.")
    note = models.CharField(max_length=200, blank=True)
    recorded_by = models.ForeignKey("auth.User", on_delete=models.SET_NULL,
        null=True, blank=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["paid_on", "id"]
        constraints = [
            models.CheckConstraint(condition=models.Q(amount__gt=0), name="invoice_payment_positive"),
            models.CheckConstraint(condition=models.Q(withheld__gte=0, withheld__lte=models.F("amount")),
                name="invoice_payment_withheld_within_amount"),
        ]

    @property
    def received(self):
        return self.amount - self.withheld

    def __str__(self):
        return f"{self.paid_on} Rp{self.amount}"


# ---------------------------------------------------------------------------
# Document numbers
# ---------------------------------------------------------------------------

class DocumentSequence(models.Model):
    """Last number issued per store, kind of document (CN, QT, RC...) and year; locked while
    issuing so numbers have no gaps."""
    store = models.ForeignKey(Store, on_delete=models.CASCADE, related_name="document_sequences")
    kind = models.CharField(max_length=8)
    year = models.PositiveSmallIntegerField()
    last_number = models.PositiveIntegerField(default=0)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["store", "kind", "year"],
            name="unique_document_sequence")]


# ---------------------------------------------------------------------------
# Nota kredit: a correction to an invoice already issued
# ---------------------------------------------------------------------------

class CreditNote(models.Model):
    """Reduces an invoice without cancelling it: goods returned, a price corrected, a discount
    granted afterwards. It lowers the sales, the PPN keluaran and what the buyer owes; anything
    beyond what they owe is refunded or kept as their credit."""
    STATUS_ISSUED, STATUS_VOID = "issued", "void"
    STATUS_CHOICES = [(STATUS_ISSUED, "Diterbitkan"), (STATUS_VOID, "Dibatalkan")]
    REASONS = [("return", "Barang diretur"), ("price", "Koreksi harga"),
        ("discount", "Diskon susulan"), ("damaged", "Barang rusak / tidak sesuai"),
        ("other", "Lainnya")]
    EXCESS_CREDIT, EXCESS_REFUND, EXCESS_PLATFORM = "credit", "refund", "platform"
    EXCESS_CHOICES = [(EXCESS_CREDIT, "Simpan sebagai kredit pelanggan"),
        (EXCESS_REFUND, "Kembalikan uang"),
        (EXCESS_PLATFORM, "Dipotong dari pencairan marketplace")]
    MARKETPLACE_CHANNELS = {"shopee", "tokopedia", "tiktok_shop", "lazada"}

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    store = models.ForeignKey(Store, on_delete=models.PROTECT, related_name="credit_notes")
    invoice = models.ForeignKey(Invoice, on_delete=models.PROTECT, related_name="credit_notes")
    number = models.CharField(max_length=40)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=STATUS_ISSUED)
    issued_on = models.DateField()
    reason = models.CharField(max_length=10, choices=REASONS, default="return")
    notes = models.TextField(blank=True)
    buyer_name = models.CharField(max_length=160)
    buyer_npwp = models.CharField(max_length=16, blank=True)
    subtotal = models.DecimalField(max_digits=14, decimal_places=2)
    tax_rate = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    tax = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    total = models.DecimalField(max_digits=14, decimal_places=2)
    # The part that reduces the invoice's balance; the rest (``paid_out``) is money the buyer
    # had already paid, refunded or kept as credit.
    applied = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    paid_out = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    excess_action = models.CharField(max_length=10, choices=EXCESS_CHOICES, default=EXCESS_CREDIT)
    bank_account = models.ForeignKey("accounting.BankAccount", on_delete=models.PROTECT,
        null=True, blank=True, related_name="+")
    # Who voided it, when and why (a person's void needs a reason; automatic ones leave it empty).
    voided_at = models.DateTimeField(null=True, blank=True)
    voided_by = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    void_reason = models.CharField(max_length=300, blank=True, default="")
    created_by = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True,
        blank=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-issued_on", "-number"]
        constraints = [
            models.UniqueConstraint(fields=["store", "number"], name="unique_store_credit_note_number"),
            models.CheckConstraint(condition=models.Q(total__gt=0), name="credit_note_positive"),
        ]

    def __str__(self):
        return self.number


class CreditNoteItem(models.Model):
    note = models.ForeignKey(CreditNote, on_delete=models.CASCADE, related_name="items")
    invoice_item = models.ForeignKey(InvoiceItem, on_delete=models.SET_NULL, null=True,
        blank=True, related_name="credited_lines")
    product = models.ForeignKey("catalog.Product", on_delete=models.SET_NULL, null=True,
        blank=True, related_name="+")
    variant = models.ForeignKey("catalog.ProductVariant", on_delete=models.SET_NULL, null=True,
        blank=True, related_name="+")
    description = models.CharField(max_length=200)
    sku = models.CharField(max_length=60, blank=True)
    quantity = models.DecimalField(max_digits=10, decimal_places=2)
    unit_price = models.DecimalField(max_digits=14, decimal_places=2)
    line_total = models.DecimalField(max_digits=14, decimal_places=2)
    restock = models.BooleanField(default=False)  # goods come back to the shelf
    restocked_cost = models.DecimalField(max_digits=14, decimal_places=2, default=0)  # per base unit
    unit_factor = models.PositiveIntegerField(default=1)  # base units in one of ``quantity`` (the invoice line's)

    class Meta:
        ordering = ["id"]


# ---------------------------------------------------------------------------
# Customer receipts and credit
# ---------------------------------------------------------------------------

class CustomerReceipt(models.Model):
    """Money received from one buyer, spread over several invoices. What no invoice takes
    stays as the buyer's credit (uang muka), to be applied to a later invoice or refunded."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    store = models.ForeignKey(Store, on_delete=models.PROTECT, related_name="customer_receipts")
    customer = models.ForeignKey("shops.Customer", on_delete=models.SET_NULL, null=True,
        blank=True, related_name="+")
    buyer_name = models.CharField(max_length=160)
    number = models.CharField(max_length=40)
    date = models.DateField()
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    deposit = models.DecimalField(max_digits=14, decimal_places=2, default=0)  # kept as credit
    # Uang muka kena PPN: the PPN inside ``deposit`` (faktur uang muka), booked to PPN keluaran on receipt.
    deposit_vat = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    method = models.CharField(max_length=20, choices=InvoicePayment.METHOD_CHOICES,
        default=InvoicePayment.METHOD_TRANSFER)
    reference = models.CharField(max_length=120, blank=True)
    bank_account = models.ForeignKey("accounting.BankAccount", on_delete=models.PROTECT,
        null=True, blank=True, related_name="+")
    note = models.CharField(max_length=200, blank=True)
    voided = models.BooleanField(default=False)
    created_by = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True,
        blank=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    @property
    def deposit_base(self):
        """DPP of a taxed uang muka: the deposit without its PPN."""
        return self.deposit - self.deposit_vat

    class Meta:
        ordering = ["-date", "-created_at"]
        constraints = [
            models.UniqueConstraint(fields=["store", "number"], name="unique_store_receipt_number"),
            models.CheckConstraint(condition=models.Q(amount__gt=0), name="receipt_positive"),
        ]


class CustomerCredit(models.Model):
    """One movement of a buyer's credit balance: positive when credit is created (an advance
    payment, an overpayment, a credit note), negative when it is used on an invoice or
    refunded. The balance is the sum of the movements that stand."""
    KINDS = [("deposit", "Uang muka / kelebihan bayar"), ("credit_note", "Nota kredit"),
        ("applied", "Dipakai untuk invoice"), ("refund", "Dikembalikan")]
    store = models.ForeignKey(Store, on_delete=models.CASCADE, related_name="customer_credits")
    customer = models.ForeignKey("shops.Customer", on_delete=models.SET_NULL, null=True,
        blank=True, related_name="+")
    buyer_name = models.CharField(max_length=160)
    kind = models.CharField(max_length=12, choices=KINDS)
    date = models.DateField()
    amount = models.DecimalField(max_digits=14, decimal_places=2)  # signed
    # Signed PPN inside ``amount`` that was already charged (a taxed uang muka); Kredit pelanggan holds amount - vat.
    vat = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    note = models.CharField(max_length=200, blank=True)
    invoice = models.ForeignKey(Invoice, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="+")
    credit_note = models.ForeignKey(CreditNote, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="+")
    receipt = models.ForeignKey(CustomerReceipt, on_delete=models.SET_NULL, null=True,
        blank=True, related_name="+")
    payment = models.OneToOneField(InvoicePayment, on_delete=models.SET_NULL, null=True,
        blank=True, related_name="credit_movement")
    voided = models.BooleanField(default=False)
    created_by = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True,
        blank=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["date", "id"]


# ---------------------------------------------------------------------------
# Penawaran (quotes) and recurring invoices
# ---------------------------------------------------------------------------

class Quote(models.Model):
    STATUS_DRAFT, STATUS_SENT, STATUS_ACCEPTED = "draft", "sent", "accepted"
    STATUS_DECLINED, STATUS_INVOICED = "declined", "invoiced"
    STATUS_CHOICES = [(STATUS_DRAFT, "Draft"), (STATUS_SENT, "Terkirim"),
        (STATUS_ACCEPTED, "Disetujui"), (STATUS_DECLINED, "Ditolak"),
        (STATUS_INVOICED, "Sudah diinvoice")]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    store = models.ForeignKey(Store, on_delete=models.PROTECT, related_name="quotes")
    customer = models.ForeignKey("shops.Customer", on_delete=models.SET_NULL, null=True,
        blank=True, related_name="+")
    number = models.CharField(max_length=40)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=STATUS_DRAFT)
    issued_on = models.DateField()
    valid_until = models.DateField(null=True, blank=True)
    buyer_name = models.CharField(max_length=160)
    company_name = models.CharField(max_length=160, blank=True)
    buyer_npwp = models.CharField(max_length=16, blank=True)
    phone = models.CharField(max_length=30, blank=True)
    address = models.TextField(blank=True)
    notes = models.TextField(blank=True)
    discount = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    shipping = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    subtotal = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    tax = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    total = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    # Sharing: the buyer's link (/q/<token>/), when it went out, was opened and answered.
    public_token = models.CharField(max_length=40, blank=True, db_index=True)
    sent_at = models.DateTimeField(null=True, blank=True)
    viewed_at = models.DateTimeField(null=True, blank=True)
    responded_at = models.DateTimeField(null=True, blank=True)
    response_note = models.CharField(max_length=300, blank=True)
    invoice = models.OneToOneField(Invoice, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="quote")
    created_by = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True,
        blank=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-issued_on", "-number"]
        constraints = [models.UniqueConstraint(fields=["store", "number"],
            name="unique_store_quote_number")]

    def __str__(self):
        return self.number


class QuoteItem(models.Model):
    quote = models.ForeignKey(Quote, on_delete=models.CASCADE, related_name="items")
    product = models.ForeignKey("catalog.Product", on_delete=models.PROTECT, related_name="+")
    # The size or colour offered; ``product`` is its parent.
    variant = models.ForeignKey("catalog.ProductVariant", on_delete=models.PROTECT, null=True, blank=True,
        related_name="+")
    description = models.CharField(max_length=200)
    sku = models.CharField(max_length=60, blank=True)
    quantity = models.PositiveIntegerField()
    unit_price = models.DecimalField(max_digits=14, decimal_places=2)
    line_total = models.DecimalField(max_digits=14, decimal_places=2)

    @property
    def pick_id(self):
        """The value the line editor's product picker uses: ``v<id>`` for a variant."""
        return f"v{self.variant_id}" if self.variant_id else str(self.product_id)

    class Meta:
        ordering = ["id"]


class RecurringInvoice(models.Model):
    """An invoice that repeats (rent, a monthly supply, a subscription): the worker issues it
    on credit on each due date and sets the next one."""
    INTERVALS = [("week", "Mingguan"), ("month", "Bulanan"), ("quarter", "Per 3 bulan"),
        ("year", "Tahunan")]
    store = models.ForeignKey(Store, on_delete=models.PROTECT, related_name="recurring_invoices")
    customer = models.ForeignKey("shops.Customer", on_delete=models.SET_NULL, null=True,
        blank=True, related_name="+")
    name = models.CharField(max_length=160)
    buyer_name = models.CharField(max_length=160)
    company_name = models.CharField(max_length=160, blank=True)
    buyer_npwp = models.CharField(max_length=16, blank=True)
    phone = models.CharField(max_length=30, blank=True)
    address = models.TextField(blank=True)
    notes = models.TextField(blank=True)
    discount = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    shipping = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    interval = models.CharField(max_length=8, choices=INTERVALS, default="month")
    next_run = models.DateField()
    end_date = models.DateField(null=True, blank=True)
    due_days = models.PositiveIntegerField(default=14)
    is_active = models.BooleanField(default=True)
    runs = models.PositiveIntegerField(default=0)
    last_error = models.CharField(max_length=300, blank=True)
    created_by = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True,
        blank=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["next_run", "id"]


class RecurringInvoiceItem(models.Model):
    recurring = models.ForeignKey(RecurringInvoice, on_delete=models.CASCADE, related_name="items")
    product = models.ForeignKey("catalog.Product", on_delete=models.PROTECT, related_name="+")
    variant = models.ForeignKey("catalog.ProductVariant", on_delete=models.PROTECT, null=True, blank=True,
        related_name="+")  # a size of the product; the invoice then takes that size's stock and cost
    quantity = models.PositiveIntegerField()
    unit_price = models.DecimalField(max_digits=14, decimal_places=2)

    @property
    def pick_id(self):
        """The value the line editor's product picker uses: ``v<id>`` for a variant."""
        return f"v{self.variant_id}" if self.variant_id else str(self.product_id)

    class Meta:
        ordering = ["id"]


class RecurringRun(models.Model):
    """One invoice generated by a recurring template; unique per template and date so the
    worker running twice issues nothing twice."""
    recurring = models.ForeignKey(RecurringInvoice, on_delete=models.CASCADE, related_name="history")
    run_date = models.DateField()
    invoice = models.ForeignKey(Invoice, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="+")

    class Meta:
        ordering = ["-run_date"]
        constraints = [models.UniqueConstraint(fields=["recurring", "run_date"],
            name="unique_recurring_run")]


class FiscalAdjustment(models.Model):
    """A line of the annual corporate tax worksheet: a positive or negative koreksi fiskal (commercial
    profit to taxable income), or a tax credit (PPh 22/23/25 already paid or withheld). Entered by the
    accountant with a note, never derived, so the worksheet shows exactly what was claimed and why."""
    POSITIVE, NEGATIVE, CREDIT = "positive", "negative", "credit"
    KINDS = [(POSITIVE, "Koreksi positif (menambah laba kena pajak)"), (NEGATIVE, "Koreksi negatif (mengurangi laba kena pajak)"),
        (CREDIT, "Kredit pajak (PPh 22/23/25 yang sudah dibayar)")]
    store = models.ForeignKey(Store, on_delete=models.PROTECT, related_name="fiscal_adjustments")
    year = models.PositiveIntegerField()
    kind = models.CharField(max_length=10, choices=KINDS)
    description = models.CharField(max_length=200)
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    created_by = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["kind", "id"]


class TaxFiling(models.Model):
    """The accountant's tracker for a tax duty that has been done (deposited and/or reported): which
    duty (``code``, e.g. ``ppn:2026-10``), when, and the reference (NTPN / BPE)."""
    store = models.ForeignKey(Store, on_delete=models.CASCADE, related_name="tax_filings")
    code = models.CharField(max_length=40)
    done_on = models.DateField()
    reference = models.CharField(max_length=80, blank=True)
    done_by = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["store", "code"], name="unique_tax_filing")]


class ReminderPolicy(models.Model):
    """Automatic payment reminders for a store (tax/reminders.py): N days before the due date and on
    chosen days after it, by email and through the store's own WhatsApp account."""
    store = models.OneToOneField(Store, on_delete=models.CASCADE, related_name="reminder_policy")
    enabled = models.BooleanField(default=False)
    days_before = models.PositiveSmallIntegerField(default=3, help_text="0: tidak ada pengingat sebelum jatuh tempo.")
    days_after = models.CharField(max_length=60, default="1,7,14", help_text="Hari setelah jatuh tempo, dipisah koma.")
    use_email = models.BooleanField(default=True)
    use_whatsapp = models.BooleanField(default=True)
    # Tahan kredit: no new credit sale to a customer with an invoice more than N days past due (tax/credit_limit.py).
    credit_hold_days = models.PositiveSmallIntegerField(null=True, blank=True,
        help_text="Kosong: tidak ditahan. 0: tahan begitu ada invoice lewat jatuh tempo.")
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"Pengingat {self.store_id}"


class ReminderLog(models.Model):
    """One row per reminder step actually attempted, so a step never goes out twice."""
    BEFORE, AFTER = "before", "after"
    EMAIL, WHATSAPP = "email", "whatsapp"
    PENDING, SENT, FAILED = "pending", "sent", "failed"
    invoice = models.ForeignKey(Invoice, on_delete=models.CASCADE, related_name="reminders")
    kind = models.CharField(max_length=10)
    offset = models.PositiveSmallIntegerField()
    channel = models.CharField(max_length=10)
    to = models.CharField(max_length=254, blank=True)
    status = models.CharField(max_length=10, default=PENDING)
    error = models.CharField(max_length=300, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["invoice", "kind", "offset", "channel"],
            name="unique_reminder_step")]


class SalesOrder(models.Model):
    """Pesanan penjualan: what the customer asked for, at agreed prices. Books nothing, holds no stock.
    Delivered through ``Delivery`` (surat jalan), invoiced from deliveries (tax/sales_orders.py)."""
    STATUS_OPEN, STATUS_PARTIAL, STATUS_FULFILLED = "open", "partial", "fulfilled"
    STATUS_CLOSED, STATUS_CANCELLED = "closed", "cancelled"
    STATUS_NEW = "new"      # placed by the customer on their order link: holds no stock until someone accepts it
    STATUS_CHOICES = [(STATUS_NEW, "Menunggu diterima"), (STATUS_OPEN, "Terbuka"), (STATUS_PARTIAL, "Sebagian terkirim"),
        (STATUS_FULFILLED, "Terkirim semua"), (STATUS_CLOSED, "Ditutup"), (STATUS_CANCELLED, "Dibatalkan")]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    store = models.ForeignKey(Store, on_delete=models.PROTECT, related_name="sales_orders")
    customer = models.ForeignKey("shops.Customer", on_delete=models.SET_NULL, null=True, blank=True, related_name="sales_orders")
    number = models.CharField(max_length=40)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=STATUS_OPEN)
    issued_on = models.DateField()
    expected_on = models.DateField(null=True, blank=True)
    buyer_name = models.CharField(max_length=160)
    company_name = models.CharField(max_length=160, blank=True)
    buyer_npwp = models.CharField(max_length=16, blank=True)
    phone = models.CharField(max_length=30, blank=True)
    address = models.TextField(blank=True)
    notes = models.TextField(blank=True)
    discount = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    shipping = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    subtotal = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    tax = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    total = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    quote = models.OneToOneField(Quote, on_delete=models.SET_NULL, null=True, blank=True, related_name="sales_order")
    via_link = models.BooleanField(default=False)     # the customer ordered it themselves (tax/order_link.py)
    created_by = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-issued_on", "-number"]
        constraints = [models.UniqueConstraint(fields=["store", "number"], name="unique_store_sales_order_number")]

    def __str__(self):
        return self.number

    @property
    def ordered_units(self):
        return sum(line.quantity for line in self.lines.all())

    @property
    def delivered_units(self):
        return sum(line.delivered_quantity for line in self.lines.all())


class SalesOrderLine(models.Model):
    order = models.ForeignKey(SalesOrder, on_delete=models.CASCADE, related_name="lines")
    product = models.ForeignKey("catalog.Product", on_delete=models.PROTECT, related_name="+")
    # The size or colour ordered; ``product`` is its parent. Its delivery takes that variant's units.
    variant = models.ForeignKey("catalog.ProductVariant", on_delete=models.PROTECT, null=True, blank=True,
        related_name="+")
    description = models.CharField(max_length=200)
    sku = models.CharField(max_length=80, blank=True)
    quantity = models.PositiveIntegerField()
    unit_price = models.DecimalField(max_digits=14, decimal_places=2)
    discount = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    unit = models.CharField(max_length=20, blank=True)
    delivered_quantity = models.PositiveIntegerField(default=0)
    invoiced_quantity = models.PositiveIntegerField(default=0)

    @property
    def reserved_quantity(self):
        return sum(row.quantity for row in self.reservations.all())

    class Meta:
        ordering = ["id"]

    @property
    def remaining(self):
        return max(0, self.quantity - self.delivered_quantity)

    @property
    def line_total(self):
        return self.quantity * self.unit_price - self.discount


class SalesOrderReservation(models.Model):
    """Units held for an open sales order line: on one warehouse level (a product) or store-wide (a variant).
    Released when they are delivered, or when the order is closed or cancelled. See ``tax/sales_orders.py``."""
    line = models.ForeignKey("SalesOrderLine", on_delete=models.CASCADE, related_name="reservations")
    inventory_level = models.ForeignKey("catalog.InventoryLevel", on_delete=models.PROTECT, null=True, blank=True,
        related_name="+")
    variant = models.ForeignKey("catalog.ProductVariant", on_delete=models.PROTECT, null=True, blank=True,
        related_name="+")
    quantity = models.PositiveIntegerField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["id"]


class Delivery(models.Model):
    """Surat jalan for a sales order: the stock document. Units leave the shelf when it is made."""
    STATUS_SHIPPED, STATUS_CANCELLED = "shipped", "cancelled"
    STATUS_CHOICES = [(STATUS_SHIPPED, "Terkirim"), (STATUS_CANCELLED, "Dibatalkan")]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    store = models.ForeignKey(Store, on_delete=models.PROTECT, related_name="deliveries")
    sales_order = models.ForeignKey(SalesOrder, on_delete=models.PROTECT, related_name="deliveries")
    number = models.CharField(max_length=40)
    delivered_on = models.DateField()
    courier = models.CharField(max_length=40, blank=True)
    tracking_number = models.CharField(max_length=100, blank=True)
    notes = models.TextField(blank=True)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=STATUS_SHIPPED)
    # The location the parcel left from ("Kirim dari gudang"); empty: the locations in priority order.
    # Cancelling puts the units back there.
    warehouse = models.ForeignKey("catalog.Warehouse", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="+")
    invoice = models.ForeignKey(Invoice, on_delete=models.SET_NULL, null=True, blank=True, related_name="deliveries")
    created_by = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-delivered_on", "-number"]
        constraints = [models.UniqueConstraint(fields=["store", "number"], name="unique_store_delivery_number")]

    def __str__(self):
        return self.number

    @property
    def value(self):
        return sum((line.unit_cost * line.quantity for line in self.lines.all()), Decimal(0))


class DeliveryLine(models.Model):
    delivery = models.ForeignKey(Delivery, on_delete=models.CASCADE, related_name="lines")
    order_line = models.ForeignKey(SalesOrderLine, on_delete=models.PROTECT, related_name="deliveries")
    product = models.ForeignKey("catalog.Product", on_delete=models.PROTECT, related_name="+")
    variant = models.ForeignKey("catalog.ProductVariant", on_delete=models.PROTECT, null=True, blank=True,
        related_name="+")
    quantity = models.PositiveIntegerField()
    unit_cost = models.DecimalField(max_digits=14, decimal_places=2)

    class Meta:
        ordering = ["id"]

    # Units the buyer sent back before the surat jalan was invoiced (``DeliveryReturn``); never invoiced.
    returned_quantity = models.PositiveIntegerField(default=0)

    @property
    def value(self):
        return self.unit_cost * self.quantity

    @property
    def kept_quantity(self):
        """Units the buyer kept: what is invoiced from this line."""
        return self.quantity - self.returned_quantity

    @property
    def kept_value(self):
        return self.unit_cost * self.kept_quantity


class DeliveryReturn(models.Model):
    """Retur surat jalan: goods from a surat jalan that is not invoiced yet come back (refused, wrong item, damaged).
    Good units go back on the shelf at their delivery cost (Persediaan 1400 / Barang terkirim 1410); damaged ones stay
    out and their cost goes to 6965 Persediaan rusak. The order owes those units again. Once the surat jalan is
    invoiced a return is a credit note on the invoice instead. Numbered ``RSJ/<year>/<n>``."""
    GOOD, DAMAGED = "good", "damaged"
    CONDITIONS = [(GOOD, "Baik, masuk stok lagi"), (DAMAGED, "Rusak, tidak bisa dijual")]

    store = models.ForeignKey(Store, on_delete=models.PROTECT, related_name="delivery_returns")
    delivery = models.ForeignKey(Delivery, on_delete=models.PROTECT, related_name="returns")
    number = models.CharField(max_length=40)
    returned_on = models.DateField()
    condition = models.CharField(max_length=10, choices=CONDITIONS, default=GOOD)
    reason = models.CharField(max_length=300, blank=True)
    voided_at = models.DateTimeField(null=True, blank=True)
    voided_by = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    void_reason = models.CharField(max_length=300, blank=True)
    created_by = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-returned_on", "-id"]
        constraints = [models.UniqueConstraint(fields=["store", "number"], name="unique_store_delivery_return_number")]

    def __str__(self):
        return self.number

    @property
    def value(self):
        return sum((line.unit_cost * line.quantity for line in self.lines.all()), Decimal(0))


class DeliveryReturnLine(models.Model):
    delivery_return = models.ForeignKey(DeliveryReturn, on_delete=models.CASCADE, related_name="lines")
    delivery_line = models.ForeignKey(DeliveryLine, on_delete=models.PROTECT, related_name="returns")
    quantity = models.PositiveIntegerField()
    unit_cost = models.DecimalField(max_digits=14, decimal_places=2)

    class Meta:
        ordering = ["id"]


class InvoiceExchange(models.Model):
    """Goods swapped after the sale (another size, another item): the original invoice stays as issued; a credit
    note takes the returned line back and a replacement invoice sells the new one, paid from that credit as far
    as it reaches. This row ties the three documents together so each one can show the others."""
    CONDITIONS = [("good", "Baik, masuk stok lagi"), ("damaged", "Rusak, tidak bisa dijual")]

    store = models.ForeignKey(Store, on_delete=models.CASCADE, related_name="invoice_exchanges")
    original_invoice = models.ForeignKey(Invoice, on_delete=models.PROTECT, related_name="exchanges_out")
    original_item = models.ForeignKey(InvoiceItem, on_delete=models.PROTECT, related_name="exchanges")
    quantity = models.DecimalField(max_digits=10, decimal_places=2)
    condition = models.CharField(max_length=10, choices=CONDITIONS, default="good")
    credit_note = models.OneToOneField(CreditNote, on_delete=models.PROTECT, related_name="exchange")
    replacement_invoice = models.OneToOneField(Invoice, on_delete=models.PROTECT, related_name="exchange_in")
    replacement_product = models.ForeignKey("catalog.Product", on_delete=models.PROTECT, related_name="+")
    replacement_variant = models.ForeignKey("catalog.ProductVariant", on_delete=models.PROTECT, null=True,
        blank=True, related_name="+")
    replacement_sku = models.CharField(max_length=80, blank=True)
    reason = models.CharField(max_length=200, blank=True)
    created_by = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at", "id"]

    def __str__(self):
        return f"{self.original_invoice.number} → {self.replacement_invoice.number}"


class MarketplaceSaleCost(models.Model):
    """What a marketplace kept from a sale entered from a sales sheet (Buat banyak invoice): its cut (Penjualan less
    Penjualan Bersih, a fee, not a discount, so the sale and its PPN stay at the full price) and the ongkir it took
    off the payout. Booked as ``("mp_sale_cost", id)``: fee 6110 + ongkir 6700 against Piutang marketplace 1300, so
    1300 holds what the marketplace will pay. Reversed when the invoice is voided."""
    invoice = models.OneToOneField(Invoice, on_delete=models.CASCADE, related_name="marketplace_cost")
    fee = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    shipping = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    date = models.DateField()
    created_at = models.DateTimeField(auto_now_add=True)

    @property
    def total(self):
        return self.fee + self.shipping


class InvoiceBatchJob(models.Model):
    """A large Buat banyak invoice run done by the worker in chunks (``invoice_batch.run_jobs``): the rows as pasted
    and the page's choices are kept, each chunk is all or nothing, and an order already invoiced is skipped, so a run
    that stopped is finished by uploading the same file again."""
    QUEUED, RUNNING, DONE, FAILED = "queued", "running", "done", "failed"
    STATUSES = [(QUEUED, "Menunggu"), (RUNNING, "Diproses"), (DONE, "Selesai"), (FAILED, "Berhenti")]
    store = models.ForeignKey(Store, on_delete=models.CASCADE, related_name="invoice_batch_jobs")
    created_by = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True, related_name="+")
    rows = models.TextField()
    options = models.JSONField(default=dict)
    status = models.CharField(max_length=10, choices=STATUSES, default=QUEUED)
    total = models.PositiveIntegerField(default=0)
    made = models.PositiveIntegerField(default=0)
    skipped = models.PositiveIntegerField(default=0)
    error = models.TextField(blank=True)
    first_number = models.CharField(max_length=40, blank=True)
    last_number = models.CharField(max_length=40, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]

    @property
    def percent(self):
        return int((self.made + self.skipped) * 100 / self.total) if self.total else 0


class InvoiceDraft(models.Model):
    """An invoice still being typed on the one invoice form: the form's fields as posted, nothing else.
    It has no number, takes no stock and books nothing; issuing it runs the same ``create_sales_invoice``
    as the form and then the draft is gone (``tax/invoice_drafts.py``)."""
    store = models.ForeignKey(Store, on_delete=models.CASCADE, related_name="invoice_drafts")
    created_by = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True, related_name="+")
    data = models.JSONField(default=dict)          # field name -> list of values, as in request.POST
    buyer_name = models.CharField(max_length=160, blank=True)
    issued_on = models.DateField(null=True, blank=True)
    line_count = models.PositiveIntegerField(default=0)
    subtotal = models.DecimalField(max_digits=16, decimal_places=2, default=0)
    error = models.TextField(blank=True)           # why the last "Terbitkan" refused it
    form_key = models.CharField(max_length=64, blank=True, db_index=True)   # the form's idem key (autosave)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["created_at", "id"]


class Salesperson(models.Model):
    """Penjual (Accurate: Penjual / salesman). Set on an invoice, defaulted from the customer; the commission
    report (``tax/salespeople.py``) multiplies ``commission_rate`` by the sales or the money collected."""
    store = models.ForeignKey(Store, on_delete=models.CASCADE, related_name="salespeople")
    name = models.CharField(max_length=120)
    code = models.CharField(max_length=20, blank=True)
    phone = models.CharField(max_length=30, blank=True)
    commission_rate = models.DecimalField(max_digits=5, decimal_places=2, default=0)   # % of DPP
    employee = models.ForeignKey("accounting.Employee", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="+")
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name"]
        constraints = [models.UniqueConstraint(fields=["store", "name"], name="unique_store_salesperson_name")]

    def __str__(self):
        return self.name


class SalesCommission(models.Model):
    """Komisi penjual booked for one month: what ``salespeople.commission`` gave on that month's basis, booked on its
    last day as Komisi penjualan 6220 / Utang komisi 2175 (``("sales_commission", id)``), then paid from a money
    account (``("sales_commission_pay", id)``, PPh 21 optionally held back). See ``tax/commissions.py``."""
    store = models.ForeignKey(Store, on_delete=models.CASCADE, related_name="sales_commissions")
    salesperson = models.ForeignKey(Salesperson, on_delete=models.PROTECT, related_name="commissions")
    month = models.DateField()   # always the first day of the month
    basis = models.CharField(max_length=10)   # "faktur" or "lunas" (salespeople.BASES)
    base_amount = models.DecimalField(max_digits=16, decimal_places=2)
    rate = models.DecimalField(max_digits=5, decimal_places=2)
    amount = models.DecimalField(max_digits=16, decimal_places=2)
    booked_on = models.DateField()
    created_by = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    voided_at = models.DateTimeField(null=True, blank=True)
    voided_by = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="+")
    void_reason = models.CharField(max_length=200, blank=True)
    # Payment: set when it is paid (or waits for approval: ``payment_pending``); cleared again by voiding the payment.
    paid_on = models.DateField(null=True, blank=True)
    paid_from = models.ForeignKey("accounting.BankAccount", on_delete=models.PROTECT, null=True, blank=True,
        related_name="+")
    withheld = models.DecimalField(max_digits=16, decimal_places=2, default=0)   # PPh 21 held back
    paid_by = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="+")
    payment_pending = models.BooleanField(default=False)

    class Meta:
        ordering = ["-month", "salesperson__name"]
        constraints = [models.UniqueConstraint(fields=["salesperson", "month"], condition=models.Q(
            voided_at__isnull=True), name="one_live_commission_per_month")]

    def __str__(self):
        return f"Komisi {self.salesperson.name} {self.month:%m/%Y}"

    @property
    def paid_out(self):
        """What reached the salesperson: the commission less the PPh held back."""
        return self.amount - self.withheld


class SalesTarget(models.Model):
    """Target penjualan: a salesperson's net sales (before PPN, after returns) wanted in one month. Compared with
    what they sold on Penjual & komisi (``salespeople.commission``); books nothing."""
    store = models.ForeignKey(Store, on_delete=models.CASCADE, related_name="sales_targets")
    salesperson = models.ForeignKey(Salesperson, on_delete=models.CASCADE, related_name="targets")
    month = models.DateField()   # always the first day of the month
    amount = models.DecimalField(max_digits=16, decimal_places=2)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["month", "salesperson__name"]
        constraints = [models.UniqueConstraint(fields=["salesperson", "month"], name="unique_sales_target_month")]


class InvoicePayLink(models.Model):
    """One "Bayar online" attempt from the invoice's buyer link (``tax/online_pay.py``): a hosted checkout on the
    company's own gateway account for the amount due then. Paid → one ``CustomerReceipt`` into the gateway's
    money account. ``reference`` is the gateway's invoice number and comes back in its notification."""
    STATUS = [("pending", "Menunggu pembayaran"), ("paid", "Dibayar"), ("expired", "Kedaluwarsa")]
    store = models.ForeignKey(Store, on_delete=models.CASCADE, related_name="+")
    invoice = models.ForeignKey(Invoice, on_delete=models.CASCADE, related_name="pay_links")
    provider = models.CharField(max_length=20)
    reference = models.CharField(max_length=40, unique=True)
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    status = models.CharField(max_length=10, choices=STATUS, default="pending")
    checkout_url = models.URLField(max_length=500, blank=True)
    receipt = models.ForeignKey("CustomerReceipt", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="+")
    payload = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    paid_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return self.reference


class ComplianceDuty(models.Model):
    """A duty a person adds to the company's calendar beside the tax ones (a licence to renew, RUPS, LKPM, BPJS, a
    lease): ``tax/compliance.py``. Doing one is a ``TaxFiling`` with code ``duty:<id>:<due date>``. The dates are the
    person's; the system knows no licence rules."""
    CATEGORIES = [("license", "Perizinan"), ("report", "Laporan ke instansi"), ("corporate", "Perseroan (RUPS, akta)"),
        ("employment", "Ketenagakerjaan & BPJS"), ("contract", "Kontrak & sewa"), ("tax", "Pajak lain"),
        ("other", "Lainnya")]
    REPEATS = [("once", "Sekali"), ("monthly", "Setiap bulan"), ("quarterly", "Setiap 3 bulan"),
        ("halfyear", "Setiap 6 bulan"), ("yearly", "Setiap tahun")]
    store = models.ForeignKey(Store, on_delete=models.CASCADE, related_name="compliance_duties")
    title = models.CharField(max_length=120)
    category = models.CharField(max_length=12, choices=CATEGORIES, default="other")
    due_on = models.DateField()
    repeat = models.CharField(max_length=10, choices=REPEATS, default="yearly")
    notes = models.CharField(max_length=300, blank=True)
    ended_on = models.DateField(null=True, blank=True)       # stopped: later dates are not shown, history stays
    created_by = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["due_on", "title"]

    def __str__(self):
        return self.title


class ComplianceReminder(models.Model):
    """Email reminders of the company's calendar (tax duties and its own): off until someone switches it on."""
    store = models.OneToOneField(Store, on_delete=models.CASCADE, related_name="compliance_reminder")
    enabled = models.BooleanField(default=False)
    recipients = models.TextField(blank=True)
    days_before = models.CharField(max_length=40, default="7,3,1")
    last_error = models.CharField(max_length=300, blank=True)

    def __str__(self):
        return f"{self.store} {'on' if self.enabled else 'off'}"


class ComplianceReminderLog(models.Model):
    """One duty reminded at one step (``7``, ``1``, ``0`` = the day itself, ``-1`` = late): never sent twice."""
    store = models.ForeignKey(Store, on_delete=models.CASCADE, related_name="+")
    code = models.CharField(max_length=60)
    step = models.SmallIntegerField()
    sent_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["store", "code", "step"], name="unique_compliance_reminder")]

    def __str__(self):
        return f"{self.code} {self.step}"


class Giro(models.Model):
    """A bilyet giro or post-dated cheque (cek mundur): a promise of money on ``due_date``, not money yet. Nothing is
    booked while it waits, so the invoice or bill it is for stays open; clearing it makes the ordinary receipt or bill
    payments (``tax/giro.py``)."""
    IN, OUT = "in", "out"
    DIRECTIONS = [(IN, "Diterima dari pelanggan"), (OUT, "Diberikan ke supplier")]
    KINDS = [("giro", "Bilyet giro"), ("cek", "Cek")]
    OPEN, CLEARED, BOUNCED, VOID = "open", "cleared", "bounced", "void"
    STATUSES = [(OPEN, "Belum cair"), (CLEARED, "Sudah cair"), (BOUNCED, "Ditolak bank"), (VOID, "Dibatalkan")]
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    store = models.ForeignKey(Store, on_delete=models.PROTECT, related_name="giros")
    direction = models.CharField(max_length=3, choices=DIRECTIONS)
    kind = models.CharField(max_length=4, choices=KINDS, default="giro")
    number = models.CharField(max_length=40)
    bank_name = models.CharField(max_length=80)      # the bank that issued the paper
    party_name = models.CharField(max_length=160)
    customer = models.ForeignKey("shops.Customer", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    supplier = models.ForeignKey("accounting.Supplier", on_delete=models.PROTECT, null=True, blank=True, related_name="giros")
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    received_on = models.DateField()                 # the day the paper changed hands
    due_date = models.DateField()
    status = models.CharField(max_length=8, choices=STATUSES, default=OPEN)
    settled_on = models.DateField(null=True, blank=True)     # cleared or refused by the bank on
    reason = models.CharField(max_length=200, blank=True)    # why it was refused or cancelled
    note = models.CharField(max_length=200, blank=True)
    # Incoming: the account it went into. Outgoing: the account it is drawn on.
    bank_account = models.ForeignKey("accounting.BankAccount", on_delete=models.PROTECT, null=True, blank=True,
        related_name="+")
    receipt = models.OneToOneField(CustomerReceipt, on_delete=models.SET_NULL, null=True, blank=True, related_name="giro")
    created_by = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["due_date", "created_at"]
        constraints = [
            models.CheckConstraint(condition=models.Q(amount__gt=0), name="giro_positive"),
            # The same paper is recorded once; a refused or cancelled one may be recorded again.
            models.UniqueConstraint(fields=["store", "direction", "bank_name", "number"],
                condition=models.Q(status__in=["open", "cleared"]), name="unique_live_giro"),
        ]

    def __str__(self):
        return self.label

    @property
    def label(self):
        return f"{'Cek' if self.kind == 'cek' else 'Giro'} {self.bank_name} {self.number}"


class GiroLine(models.Model):
    """The part of a giro meant for one invoice (incoming) or one supplier bill (outgoing)."""
    giro = models.ForeignKey(Giro, on_delete=models.CASCADE, related_name="lines")
    invoice = models.ForeignKey(Invoice, on_delete=models.CASCADE, null=True, blank=True, related_name="giro_lines")
    bill = models.ForeignKey("accounting.Bill", on_delete=models.CASCADE, null=True, blank=True, related_name="giro_lines")
    amount = models.DecimalField(max_digits=14, decimal_places=2)

    class Meta:
        constraints = [models.CheckConstraint(condition=models.Q(amount__gt=0), name="giro_line_positive")]

    def __str__(self):
        return f"{self.giro_id}: {self.amount}"


class InvoiceHandover(models.Model):
    """Tukar faktur: several unpaid invoices handed to one customer on one paper, and the day the customer promises to
    pay them. Only a record of the handing over: it books nothing and changes no invoice (``tax/handovers.py``)."""
    LIVE, VOID = "live", "void"
    STATUSES = [(LIVE, "Berlaku"), (VOID, "Dibatalkan")]
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    store = models.ForeignKey(Store, on_delete=models.PROTECT, related_name="invoice_handovers")
    number = models.CharField(max_length=40)
    customer = models.ForeignKey("shops.Customer", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    party_name = models.CharField(max_length=160)
    handed_on = models.DateField()
    promised_on = models.DateField(null=True, blank=True)    # often only known once the customer has the paper
    received_by = models.CharField(max_length=120, blank=True)
    note = models.CharField(max_length=200, blank=True)
    status = models.CharField(max_length=8, choices=STATUSES, default=LIVE)
    reason = models.CharField(max_length=200, blank=True)    # why it was cancelled
    created_by = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-handed_on", "-created_at"]
        constraints = [models.UniqueConstraint(fields=["store", "number"], name="unique_handover_number")]

    def __str__(self):
        return self.number


class InvoiceHandoverLine(models.Model):
    """One invoice on the paper, with what was still owed on it that day (what the printed paper says)."""
    handover = models.ForeignKey(InvoiceHandover, on_delete=models.CASCADE, related_name="lines")
    invoice = models.ForeignKey(Invoice, on_delete=models.CASCADE, related_name="handover_lines")
    amount = models.DecimalField(max_digits=14, decimal_places=2)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["handover", "invoice"], name="unique_handover_invoice")]

    def __str__(self):
        return f"{self.handover_id}: {self.amount}"
