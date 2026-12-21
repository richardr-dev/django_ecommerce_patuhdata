"""Bayar online: the buyer pays a sales invoice from its link (``/i/<token>/``) with QRIS, virtual account or
e-wallet on the company's **own** DOKU or Xendit account (``StorePaymentSettings``, never the platform's: the
money goes straight to the company, so the platform holds no funds). Xendit: a payment session
(``create_session``), its ``payment_session.completed`` notification on the company's keyed URL →
``handle_xendit``; there is no status lookup, so a late notification simply leaves the link pending.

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
WALLETS = {"doku": ("Saldo DOKU", "DOKU"), "xendit": ("Saldo Xendit", "Xendit")}
GATEWAYS = tuple(WALLETS)


class PayError(ValueError):
    pass


def _account(store):
    from apps.integrations.payments import store_payment_settings
    return store_payment_settings(store)


def offered(store):
    """The invoice link shows "Bayar online": the company switched it on and its own gateway account is ready."""
    account = _account(store)
    return bool(account and account.invoice_online_pay and account.gateway in GATEWAYS and account.gateway_ready)


def payable(invoice):
    """What the buyer can pay online now (whole rupiah, rounded up), 0 when nothing."""
    if invoice.status in (Invoice.STATUS_DRAFT, Invoice.STATUS_VOID) or invoice.currency:
        return Decimal(0)
    return invoice.amount_due.to_integral_value(rounding=ROUND_CEILING)


def _provider(store):
    from apps.integrations.payments import get_payment_provider
    return get_payment_provider(_account(store).gateway, store=store, store_account=True)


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
    gateway = _account(invoice.store).gateway
    link = InvoicePayLink.objects.create(store=invoice.store, invoice=invoice, provider=gateway,
        reference=f"{PREFIX}{uuid.uuid4().hex[:24].upper()}", amount=amount)
    phone = (getattr(invoice.order, "phone", "") if invoice.order_id else "") or ""
    try:
        provider = _provider(invoice.store)
        if gateway == "xendit":
            session, link.checkout_url = provider.create_session(reference=link.reference, amount=amount,
                description=f"Invoice {invoice.number} · {invoice.seller_name}", customer_name=invoice.buyer_name,
                phone=phone, return_url=return_url)
            link.payload = {"session_id": session}
        else:
            customer = {"name": (invoice.buyer_name or "Pembeli")[:60]}
            if phone:
                customer["phone"] = phone[:20]
            link.checkout_url = provider.create_checkout(invoice_number=link.reference, amount=int(amount),
                customer=customer, request_id=uuid.uuid4().hex, callback_url=return_url)
    except ProviderError as error:
        logger.warning("%s checkout for invoice %s failed: %s", gateway, invoice.pk, error)
        link.status = "expired"
        link.save(update_fields=["status"])
        raise PayError("Halaman pembayaran belum bisa dibuka. Coba lagi sebentar lagi, atau bayar dengan "
            "transfer.") from error
    link.save(update_fields=["checkout_url", "payload"])
    audit_log(invoice.store, None, "invoice.online_pay_started", invoice, reference=link.reference,
        amount=str(amount))
    return link


def wallet(store, provider="doku"):
    """The company's "Saldo DOKU" / "Saldo Xendit" money account, made when missing."""
    from apps.accounting import bank
    from apps.accounting.models import BankAccount
    name, label = WALLETS.get(provider, WALLETS["doku"])
    return BankAccount.objects.filter(store=store, name__iexact=name).first() or bank.add_bank_account(
        store, name=name, kind="ewallet", bank_name=label)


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
        reference=f"{WALLETS.get(link.provider, WALLETS['doku'])[1]} {link.reference}",
        bank_account=wallet(link.store, link.provider),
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


def handle_xendit(store, event_type, data, event_id, payload):
    """Xendit's payment-session notification for a ``PI…`` reference: ``(body, status)``."""
    from apps.orders.models import PaymentEvent
    link = InvoicePayLink.objects.filter(store=store, reference=data.get("reference_id", ""),
        provider="xendit").first()
    if link is None:
        return {"error": "Invoice payment not found"}, 404
    _event, created = PaymentEvent.objects.get_or_create(store=store, provider="xendit", external_id=event_id,
        defaults={"event_type": event_type, "payload": payload})
    if not created:
        return {"received": True, "duplicate": True}, 200
    session = (link.payload or {}).get("session_id")
    if session and data.get("payment_session_id") and data["payment_session_id"] != session:
        return {"error": "Payment reference mismatch"}, 400
    if event_type == "payment_session.expired" and link.status == "pending":
        link.status = "expired"
        link.save(update_fields=["status"])
        return {"received": True}, 200
    if event_type != "payment_session.completed":
        return {"received": True}, 200
    if data.get("currency", "IDR") != "IDR":
        return {"error": "Currency mismatch"}, 400
    try:
        settle(link, amount=data.get("amount", -1), payload=data)
    except PayError as error:
        logger.warning("Xendit invoice payment %s refused: %s", link.reference, error)
        return {"error": str(error)}, 400
    return {"received": True}, 200


class _Ref:
    def __init__(self, reference):
        self.payment_reference = reference


def refresh(link):
    """Ask DOKU (Xendit: wait for its notification) about a pending link (the buyer came back before the notification): settles it when paid.
    Returns the link's status; a gateway problem leaves it pending."""
    from apps.integrations.payments import ProviderError
    if link.status != "pending" or link.provider != "doku" or not offered(link.store):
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
