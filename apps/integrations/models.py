import uuid
from datetime import timedelta

from django.db import models
from django.utils import timezone

from apps.shops.currency import angka
from apps.shops.models import Store

from .secrets import decrypt, encrypt


class IntegrationCredential(models.Model):
    store = models.ForeignKey(Store, on_delete=models.CASCADE, related_name="integrations")
    provider = models.CharField(max_length=40)
    encrypted_config = models.JSONField(default=dict, help_text="Use AWS Secrets Manager in production; never store raw card data.")
    is_active = models.BooleanField(default=True)
    class Meta:
        constraints = [models.UniqueConstraint(fields=["store", "provider"], name="unique_store_provider")]

class StorePaymentSettings(models.Model):
    """Where a store's buyers pay: the seller's own gateway account and/or bank account."""
    GATEWAYS = [("", "Belum terhubung"), ("doku", "DOKU"), ("xendit", "Xendit")]
    store = models.OneToOneField(Store, on_delete=models.CASCADE, related_name="payment_settings")
    # Identifies the store in its gateway notification URL without exposing the store ID.
    webhook_key = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    gateway = models.CharField(max_length=20, choices=GATEWAYS, blank=True)
    doku_client_id = models.CharField(max_length=80, blank=True)
    encrypted_secret_key = models.TextField(blank=True)  # DOKU secret key or Xendit secret API key
    encrypted_webhook_token = models.TextField(blank=True)  # Xendit callback verification token
    bank_transfer_enabled = models.BooleanField(default=False)
    bank_name = models.CharField(max_length=60, blank=True)
    bank_account_number = models.CharField(max_length=40, blank=True)
    bank_account_holder = models.CharField(max_length=120, blank=True)
    # "DOKU Lakuin": take QRIS / VA / e-wallet through the platform's DOKU account instead of the
    # seller's own; Lakuin holds the money and transfers it to the bank account above.
    use_platform_gateway = models.BooleanField(default=False)
    # "Bayar online" on the buyer link of a sales invoice, through the company's own DOKU account only.
    invoice_online_pay = models.BooleanField(default=False)
    updated_at = models.DateTimeField(auto_now=True)

    @property
    def secret_key(self):
        return decrypt(self.encrypted_secret_key)

    @secret_key.setter
    def secret_key(self, value):
        self.encrypted_secret_key = encrypt(value)

    @property
    def webhook_token(self):
        return decrypt(self.encrypted_webhook_token)

    @webhook_token.setter
    def webhook_token(self, value):
        self.encrypted_webhook_token = encrypt(value)

    @property
    def gateway_ready(self):
        if self.gateway == "doku":
            return bool(self.doku_client_id and self.secret_key)
        if self.gateway == "xendit":
            return bool(self.secret_key and self.webhook_token)
        return False

    @property
    def bank_transfer_ready(self):
        return bool(self.bank_transfer_enabled and self.bank_name and self.bank_account_number
            and self.bank_account_holder)


class PlatformPayout(models.Model):
    """Lakuin transferring a store's DOKU Lakuin balance to the store's bank account. The seller
    requests it; the platform team transfers and records the reference in the admin."""
    STATUS = [("requested", "Diajukan"), ("paid", "Sudah ditransfer"), ("rejected", "Ditolak")]
    store = models.ForeignKey(Store, on_delete=models.PROTECT, related_name="platform_payouts")
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    status = models.CharField(max_length=20, choices=STATUS, default="requested")
    # The bank account at the time of the request, so a later change cannot redirect it.
    bank_name = models.CharField(max_length=60)
    bank_account_number = models.CharField(max_length=40)
    bank_account_holder = models.CharField(max_length=120)
    transfer_reference = models.CharField(max_length=120, blank=True)
    note = models.CharField(max_length=300, blank=True)
    requested_by = models.ForeignKey("auth.User", on_delete=models.SET_NULL, null=True,
        related_name="+")
    requested_at = models.DateTimeField(auto_now_add=True)
    paid_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-requested_at"]
        constraints = [models.CheckConstraint(condition=models.Q(amount__gt=0),
            name="platform_payout_positive")]

    def __str__(self):
        return f"{self.store.name} · Rp{angka(self.amount)} · {self.get_status_display()}"


class OutboxEvent(models.Model):
    MAX_ATTEMPTS = 8
    STATUS = [("pending", "Pending"), ("processing", "Processing"),
        ("succeeded", "Succeeded"), ("failed", "Failed"),
        ("dead", "Dead (needs manual retry)")]
    store = models.ForeignKey(Store, on_delete=models.CASCADE)
    topic = models.CharField(max_length=100)
    aggregate_id = models.CharField(max_length=160)
    payload = models.JSONField(default=dict)
    processed_at = models.DateTimeField(null=True, blank=True)
    status = models.CharField(max_length=20, choices=STATUS, default="pending")
    attempts = models.PositiveIntegerField(default=0)
    last_attempt_at = models.DateTimeField(null=True, blank=True)
    next_retry_at = models.DateTimeField(null=True, blank=True)
    last_error = models.TextField(blank=True)
    response = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)

    def schedule_retry(self, error):
        self.last_error = str(error)[:2000]
        self.last_attempt_at = timezone.now()
        if self.attempts >= self.MAX_ATTEMPTS:
            self.status, self.next_retry_at = "dead", None
        else:
            self.status = "failed"
            self.next_retry_at = timezone.now() + timedelta(minutes=min(60, 2 ** self.attempts))
        self.save(update_fields=["attempts", "status", "last_error", "last_attempt_at", "next_retry_at"])

    def requeue(self):
        """Give a dead or failed event a fresh set of attempts (manual retry)."""
        self.status, self.attempts, self.next_retry_at, self.last_error = "pending", 0, timezone.now(), ""
        self.save(update_fields=["status", "attempts", "next_retry_at", "last_error"])


class WorkerHeartbeat(models.Model):
    """Last time each background loop finished a cycle; surfaced by /healthz/ for alerting."""
    name = models.CharField(max_length=60, primary_key=True)
    last_seen_at = models.DateTimeField()
    last_error = models.TextField(blank=True)

    @classmethod
    def beat(cls, name, error=""):
        cls.objects.update_or_create(name=name, defaults={"last_seen_at": timezone.now(),
            "last_error": str(error)[:2000]})


class StoreWhatsAppSettings(models.Model):
    """The seller's own WhatsApp sender: buyers get order updates from the store's number, sent
    through the seller's Fonnte device or Meta WhatsApp Cloud API account."""
    PROVIDERS = [("", "Nonaktif"), ("fonnte", "Fonnte"), ("cloud_api", "WhatsApp Cloud API (Meta)")]
    store = models.OneToOneField(Store, on_delete=models.CASCADE, related_name="whatsapp_settings")
    provider = models.CharField(max_length=20, choices=PROVIDERS, blank=True)
    encrypted_token = models.TextField(blank=True)  # Fonnte device token or Meta access token
    phone_number_id = models.CharField(max_length=40, blank=True)  # Cloud API sender
    template_name = models.CharField(max_length=80, blank=True)  # Cloud API: body "{{1}}"
    template_language = models.CharField(max_length=10, default="id")
    notify_order_created = models.BooleanField(default=True)
    notify_payment_received = models.BooleanField(default=True)
    notify_shipped = models.BooleanField(default=True)
    notify_delivered = models.BooleanField(default=True)
    notify_cancelled = models.BooleanField(default=True)
    # The seller's own number: gets a message for every newly paid order.
    seller_alert_phone = models.CharField(max_length=30, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    @property
    def token(self):
        return decrypt(self.encrypted_token)

    @token.setter
    def token(self, value):
        self.encrypted_token = encrypt(value)

    @property
    def ready(self):
        if self.provider == "fonnte":
            return bool(self.token)
        if self.provider == "cloud_api":
            return bool(self.token and self.phone_number_id and self.template_name)
        return False


class WhatsAppMessage(models.Model):
    """Every WhatsApp message Lakuin tried to send for a store, so a retry never sends twice and
    the seller can see what buyers received."""
    STATUS = [("sent", "Terkirim"), ("failed", "Gagal")]
    store = models.ForeignKey(Store, on_delete=models.CASCADE, related_name="whatsapp_messages")
    order = models.ForeignKey("orders.Order", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="whatsapp_messages")
    outbox_event = models.ForeignKey(OutboxEvent, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="+")
    kind = models.CharField(max_length=30)
    to = models.CharField(max_length=20)
    body = models.TextField()
    status = models.CharField(max_length=10, choices=STATUS)
    provider = models.CharField(max_length=20)
    provider_message_id = models.CharField(max_length=120, blank=True)
    error = models.CharField(max_length=300, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["store", "-created_at"])]
