"""Bayar online: the buyer pays a sales invoice from its link (``/i/<token>/``) with QRIS, virtual account or
e-wallet on the company's **own** DOKU account (``StorePaymentSettings``, never the platform's: the money goes
straight to the company, so the platform holds no funds).

``start`` opens a DOKU hosted checkout for what is due now (an ``InvoicePayLink``, reference ``PI…`` = DOKU's
invoice number). DOKU's notification (``integrations.views.doku_webhook`` on the company's keyed URL →
``handle_doku``) or the buyer coming back (``refresh``, DOKU's status API) settles it once: one
``CustomerReceipt`` into the company's "Saldo DOKU" money account (an e-wallet ``BankAccount`` made when
missing), allocated to the invoice, any rest kept as customer credit. Withdrawing the DOKU balance to the bank is
a Kas & bank transfer; DOKU's fee is booked when it is known (Kas & bank or the bank statement), as for any
gateway.
"""
import logging
import uuid
from decimal import ROUND_CEILING, Decimal

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from apps.shops.audit import log as audit_log

from .models import Invoice, InvoicePayLink, InvoicePayment

logger = logging.getLogger(__name__)
PREFIX = "PI"
WALLET_NAME = "Saldo DOKU"


class PayError(ValueError):
    pass


def _account(store):
    from apps.integrations.payments import store_payment_settings
    return store_payment_settings(store)


def offered(store):
    """The invoice link shows "Bayar online": the company switched it on and its own DOKU account is ready."""
    account = _account(store)
    return bool(account and account.invoice_online_pay and account.gateway == "doku" and account.gateway_ready)


def payable(invoice):
    """What the buyer can pay online now (whole rupiah, rounded up), 0 when nothing."""
    if invoice.status in (Invoice.STATUS_DRAFT, Invoice.STATUS_VOID) or invoice.currency:
        return Decimal(0)
    return invoice.amount_due.to_integral_value(rounding=ROUND_CEILING)


def _provider(store):
    from apps.integrations.payments import DokuPaymentProvider
    account = _account(store)
    return DokuPaymentProvider(client_id=account.doku_client_id, secret_key=account.secret_key)


def start(invoice, *, return_url=""):
    """The checkout URL to send the buyer to: a pending link for the same amount still open is reused."""
    from apps.integrations.payments import ProviderError
    if not offered(invoice.store):
        raise PayError("Pembayaran online belum tersedia untuk invoice ini.")
    amount = payable(invoice)
    if amount <= 0:
        raise PayError("Invoice ini sudah lunas atau tidak bisa dibayar online.")
    fresh = timezone.now() - timezone.timedelta(minutes=max(settings.DOKU_PAYMENT_DUE_MINUTES - 5, 5))
    open_link = invoice.pay_links.filter(status="pending", amount=amount, created_at__gte=fresh).exclude(
        checkout_url="").first()
    if open_link is not None:
        return open_link
    link = InvoicePayLink.objects.create(store=invoice.store, invoice=invoice, provider="doku",
        reference=f"{PREFIX}{uuid.uuid4().hex[:24].upper()}", amount=amount)
    customer = {"name": (invoice.buyer_name or "Pembeli")[:60]}
    phone = getattr(invoice.order, "phone", "") if invoice.order_id else ""
    if phone:
        customer["phone"] = phone[:20]
    try:
        link.checkout_url = _provider(invoice.store).create_checkout(invoice_number=link.reference,
            amount=int(amount), customer=customer, request_id=uuid.uuid4().hex, callback_url=return_url)
    except ProviderError as error:
        logger.warning("DOKU checkout for invoice %s failed: %s", invoice.pk, error)
        link.status = "expired"
        link.save(update_fields=["status"])
        raise PayError("Halaman pembayaran belum bisa dibuka. Coba lagi sebentar lagi, atau bayar dengan "
            "transfer.") from error
    link.save(update_fields=["checkout_url"])
    audit_log(invoice.store, None, "invoice.online_pay_started", invoice, reference=link.reference,
        amount=str(amount))
    return link


def wallet(store):
    """The company's "Saldo DOKU" money account, made when missing."""
    from apps.accounting import bank
    from apps.accounting.models import BankAccount
    return BankAccount.objects.filter(store=store, name__iexact=WALLET_NAME).first() or bank.add_bank_account(
        store, name=WALLET_NAME, kind="ewallet", bank_name="DOKU")


@transaction.atomic
def settle(link, *, amount, payload=None):
    """Record the payment of ``link`` once. Returns the receipt (``None`` when it was already settled).
    Raises ``PayError`` when the amount paid is not the amount asked."""
    from .receipts import invoice_party, receive_payment
    link = InvoicePayLink.objects.select_for_update().select_related("invoice", "store").get(pk=link.pk)
    if link.status == "paid":
        return None
    amount = Decimal(str(amount))
    if amount != link.amount:
        raise PayError(f"Jumlah dibayar {amount} tidak sama dengan yang ditagih {link.amount}.")
    invoice = Invoice.objects.select_for_update().get(pk=link.invoice_id)
    customer, name = invoice_party(invoice)
    part = min(amount, invoice.amount_due) if invoice.status != Invoice.STATUS_VOID else Decimal(0)
    receipt = receive_payment(link.store, customer=customer, buyer_name=name, date=timezone.localdate(),
        amount=amount, method=InvoicePayment.METHOD_ONLINE, allocations=[(invoice, part)] if part > 0 else [],
        reference=f"DOKU {link.reference}", bank_account=wallet(link.store),
        note=f"Bayar online dari link invoice {invoice.number}")
    link.status, link.receipt, link.paid_at = "paid", receipt, timezone.now()
    link.payload = payload or {}
    link.save(update_fields=["status", "receipt", "paid_at", "payload"])
    audit_log(link.store, None, "invoice.paid_online", invoice, reference=link.reference, amount=str(amount),
        receipt=receipt.number)
    return receipt


def handle_doku(store, reference, request_id, payload):
    """DOKU's SUCCESS notification for a ``PI…`` reference: ``(body, status)`` for the webhook's answer."""
    from apps.orders.models import PaymentEvent
    link = InvoicePayLink.objects.filter(store=store, reference=reference).first()
    if link is None:
        return {"error": "Invoice payment not found"}, 404
    _event, created = PaymentEvent.objects.get_or_create(store=store, provider="doku", external_id=request_id,
        defaults={"event_type": "SUCCESS", "payload": payload})
    if not created:
        return {"received": True, "duplicate": True}, 200
    amount = (payload.get("order") or {}).get("amount", -1)
    try:
        settle(link, amount=amount, payload=payload)
    except PayError as error:
        logger.warning("DOKU invoice payment %s refused: %s", reference, error)
        return {"error": str(error)}, 400
    return {"received": True}, 200


class _Ref:
    def __init__(self, reference):
        self.payment_reference = reference


def refresh(link):
    """Ask DOKU about a pending link (the buyer came back before the notification): settles it when paid.
    Returns the link's status; a gateway problem leaves it pending."""
    from apps.integrations.payments import ProviderError
    if link.status != "pending" or not offered(link.store):
        return link.status
    try:
        status = _provider(link.store).fetch_status(_Ref(link.reference))
    except ProviderError:
        return link.status
    if status.state == "paid":
        try:
            settle(link, amount=status.amount, payload=status.payload)
        except PayError as error:
            logger.warning("DOKU invoice payment %s refused: %s", link.reference, error)
            return link.status
        return "paid"
    return link.status
