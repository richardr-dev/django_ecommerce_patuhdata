"""Buyers' contact details: hidden from people who do not need them, cleared after a period, erased on request.

* **Hiding**: ``{% contact %}`` (``templatetags/contacts.py``) and the CSV / Excel exports show a shortened phone number,
  email and address to a role without ``customers.contacts``.
* **Clearing after a period** (``Store.buyer_retention_months``, empty = never, the default): ``clear_due`` runs in the
  daily worker. It covers buyers nobody saved as a customer: marketplace and walk-in orders. A customer card the company
  made or approved is theirs to keep.
* **Erasing one buyer** (``erase_customer``): the card, the orders and the quotes lose the person.

Never touched: invoices, credit notes, receipts and the ledger (issued documents), amounts, goods, city and province.
A name becomes a code made from the old name and phone, the same for every order of that buyer, so buyer counts stay right.
Importing the same file again does not bring anything back: an order that exists is skipped, and ``crm.py`` never makes a
customer from a cleared order."""
import hashlib
import hmac
import re
from datetime import datetime, time, timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from .models import AuditLog, Customer, Store

PERIODS = (3, 6, 12, 24, 36, 60, 120)      # months a company may choose; which one is right is its own decision
CHUNK = 500
RECENT_DAYS = 30                            # a younger paid order may still have to be sent or returned
MOVING = ("confirmed", "allocated", "picking", "packed", "shipped", "refund_requested")
OPEN_INVOICE = ("draft", "issued", "partial", "overdue")
CLOSED_RETURN = ("rejected", "refunded", "completed")
PAYLOAD_KEYS = {"phone", "email", "customer_name", "shipping_address", "address", "name"}


class PrivacyError(ValueError):
    pass


# Hiding

def mask_phone(value):
    text = str(value or "").strip()
    return text if len(text) < 6 else f"{text[:4]}••••{text[-2:]}"


def mask_email(value):
    name, at, domain = str(value or "").partition("@")
    return f"{name[:1]}•••@{domain}" if at else ("•••" if name else "")


def mask_address(value):
    return "Alamat disembunyikan" if str(value or "").strip() not in ("", "-") else str(value or "")


MASKS = {"phone": mask_phone, "email": mask_email, "address": mask_address}


# Clearing

def code_name(store, phone, name):
    """``Pembeli 7F3A2C1B``: the same for one buyer's orders, and not readable back without the server's key."""
    digits = re.sub(r"\D", "", phone or "")[-9:]
    who = f"{store.pk}|{digits or (name or '').strip().lower()}"
    return "Pembeli " + hmac.new(settings.SECRET_KEY.encode(), who.encode(), hashlib.sha256).hexdigest()[:8].upper()


def _clear_orders(store, orders):
    """Take the person out of these orders; returns how many. Money, goods, city and province stay."""
    from apps.integrations.models import OutboxEvent
    from apps.orders.models import Order
    now, done = timezone.now(), 0
    ids = list(orders.values_list("pk", flat=True))
    for start in range(0, len(ids), CHUNK):
        part = list(Order.objects.filter(store=store, pk__in=ids[start:start + CHUNK]).only(
            "pk", "customer_name", "phone"))
        for order in part:
            order.customer_name = code_name(store, order.phone, order.customer_name)
            order.phone = order.shipping_address = "-"
            order.email = order.address_label = order.district = order.village = order.postal_code = ""
            order.contacts_cleared_at = now
        Order.objects.bulk_update(part, ["customer_name", "phone", "shipping_address", "email", "address_label",
            "district", "village", "postal_code", "contacts_cleared_at"])
        events = [e for e in OutboxEvent.objects.filter(store=store, status__in=("succeeded", "dead"),
            aggregate_id__in=[str(o.pk) for o in part]) if isinstance(e.payload, dict) and PAYLOAD_KEYS & set(e.payload)]
        for event in events:
            event.payload = {k: v for k, v in event.payload.items() if k not in PAYLOAD_KEYS}
        OutboxEvent.objects.bulk_update(events, ["payload"])
        done += len(part)
    return done


def _clear_buyers(buyers):
    done = 0
    for buyer in buyers:
        buyer.name = buyer.phone = buyer.last_address = ""
        buyer.external_id = f"dihapus-{buyer.pk}"
        buyer.save(update_fields=["name", "phone", "last_address", "external_id"])
        done += 1
    return done


def _clear_card(customer):
    customer.name = code_name(customer.store, customer.phone, customer.name)
    customer.email = customer.phone = customer.company_name = customer.npwp = customer.address = ""
    customer.tags = customer.order_token = ""
    customer.customer_code = f"DIHAPUS-{customer.pk.hex[:12].upper()}"
    customer.accepts_marketing = False
    customer.save()


def _cutoff(months, today):
    from apps.accounting.adjustments import add_months
    return timezone.make_aware(datetime.combine(add_months(today, -months), time.min))


def due_orders(store, months, today=None):
    """Orders whose buyer is cleared at ``months``: older than that, paid or without an invoice, not on the way,
    without an open return, and not of a customer the company saved."""
    from apps.orders.models import Order, ReturnRequest
    from apps.tax.models import Invoice
    saved = ~Q(status=Customer.STATUS_PENDING)
    mine = Customer.objects.filter(saved, store=store)
    waiting = ReturnRequest.objects.filter(order__store=store).exclude(status__in=CLOSED_RETURN)
    unpaid = Invoice.objects.filter(store=store, status__in=OPEN_INVOICE)
    linked = Order.objects.filter(store=store, channel_order__buyer__customer__in=mine)
    return (Order.objects.filter(store=store, contacts_cleared_at__isnull=True,
            created_at__lt=_cutoff(months, today or timezone.localdate()))
        .filter(Q(customer__isnull=True) | Q(customer__status=Customer.STATUS_PENDING))
        .exclude(status__in=MOVING).exclude(pk__in=waiting.values("order_id"))
        .exclude(pk__in=unpaid.values("order_id")).exclude(pk__in=linked.values("pk")))


def due_files(store, months, today=None):
    """Kept order files (they hold names and addresses) whose newest order is older than the period."""
    from apps.channels.models import ImportedFile
    cutoff = _cutoff(months, today or timezone.localdate())
    return ImportedFile.objects.filter(store=store, kind=ImportedFile.ORDERS).exclude(file="").filter(
        Q(last_date__lt=timezone.localdate(cutoff)) | Q(last_date__isnull=True, last_uploaded_at__lt=cutoff))


def clear_due(store, today=None):
    """One company's daily run. ``{"orders", "buyers", "files"}``; nothing when the company chose no period."""
    from apps.channels import import_files
    from apps.channels.models import ChannelBuyer, ChannelOrder
    months = store.buyer_retention_months
    if not months:
        return {}
    with transaction.atomic():
        orders = _clear_orders(store, due_orders(store, months, today))
        # A marketplace profile goes once every order it points at is cleared.
        still = ChannelOrder.objects.filter(channel__store=store, buyer__isnull=False,
            order__contacts_cleared_at__isnull=True).values("buyer_id")
        gone = ChannelBuyer.objects.filter(store=store, channel_orders__order__contacts_cleared_at__isnull=False).exclude(
            pk__in=still).exclude(external_id__startswith="dihapus-").exclude(
            pk__in=Customer.objects.filter(store=store, channel_buyer__isnull=False).exclude(
                status=Customer.STATUS_PENDING).values("channel_buyer_id")).distinct()
        gone = list(gone)
        for card in Customer.objects.filter(store=store, channel_buyer__in=gone, status=Customer.STATUS_PENDING):
            _clear_card(card)
        buyers = _clear_buyers(gone)
    files = 0
    for kept in due_files(store, months, today):
        import_files.remove(kept)
        files += 1
    result = {"orders": orders, "buyers": buyers, "files": files}
    if any(result.values()):
        AuditLog.objects.create(store=store, action="privacy.cleared", object_type="Store", object_id=str(store.pk),
            details={"months": months, **result})
    return result


def run_all(today=None):
    """The daily worker's step: how many orders were cleared over all companies."""
    return sum(clear_due(store, today).get("orders", 0)
        for store in Store.objects.filter(buyer_retention_months__isnull=False))


def set_retention(store, months, *, actor=None):
    if months is not None and months not in PERIODS:
        raise PrivacyError("Pilih jangka waktu dari daftar.")
    before = store.buyer_retention_months
    if before == months:
        return False
    store.buyer_retention_months = months
    store.save(update_fields=["buyer_retention_months"])
    AuditLog.objects.create(store=store, actor=actor, action="privacy.period_changed", object_type="Store",
        object_id=str(store.pk), details={"from": before, "to": months})
    return True


# Erasing one buyer

def _orders_of(customer):
    from apps.orders.models import Order
    who = Q(customer=customer)
    if customer.channel_buyer_id:
        who |= Q(channel_order__buyer_id=customer.channel_buyer_id, customer__isnull=True)
    if customer.phone.strip() not in ("", "-"):
        who |= Q(phone=customer.phone, customer__isnull=True)
    return Order.objects.filter(who, store=customer.store)


def is_erased(customer):
    return customer.customer_code.startswith("DIHAPUS-")


def erase_blockers(customer):
    """Why this buyer cannot be erased yet, as sentences; empty when they can."""
    from apps.orders.models import ReturnRequest
    from apps.tax.models import Invoice, Quote, RecurringInvoice, SalesOrder
    from apps.tax.receipts import credit_balance
    store, orders = customer.store, _orders_of(customer)
    recent = timezone.now() - timedelta(days=RECENT_DAYS)
    counts = [
        (Invoice.objects.filter(order__in=orders, status__in=OPEN_INVOICE).count(), "invoice belum lunas"),
        (orders.filter(Q(status__in=MOVING) | Q(status__in=("pending", "paid"), created_at__gte=recent)).count(),
            f"pesanan masih berjalan atau belum {RECENT_DAYS} hari"),
        (ReturnRequest.objects.filter(order__in=orders).exclude(status__in=CLOSED_RETURN).count(), "retur belum selesai"),
        (SalesOrder.objects.filter(customer=customer, status__in=("new", "open", "partial")).count(),
            "pesanan penjualan masih terbuka"),
        (Quote.objects.filter(customer=customer, status__in=("draft", "sent", "accepted")).count(),
            "penawaran masih terbuka"),
        (RecurringInvoice.objects.filter(customer=customer, is_active=True).count(), "invoice berulang masih aktif"),
    ]
    reasons = [f"{count} {text}" for count, text in counts if count]
    if credit_balance(store, customer, customer.name):
        reasons.append("masih punya saldo kredit")
    return reasons


@transaction.atomic
def erase_customer(store, customer_id, *, actor=None):
    """Take one person out of the card, orders, quotes, sales orders, drafts and mailing history. Returns
    ``{"orders", "files"}``: ``files`` are kept order files that still name them (a file cannot be edited, only
    removed whole on File impor)."""
    from apps.channels.models import ImportedFile, ImportedRow
    from apps.orders.models import CommerceSession, GiftCard
    from apps.shops.models import EmailBroadcastRecipient
    from apps.tax.models import InvoiceDraft, InvoiceHandover, Quote, RecurringInvoice, SalesOrder
    customer = Customer.objects.select_for_update(of=("self",)).select_related("store", "channel_buyer").filter(
        store=store, pk=customer_id).first()
    if customer is None:
        raise PrivacyError("Pelanggan tidak ditemukan.")
    if is_erased(customer):
        raise PrivacyError("Data pelanggan ini sudah dihapus.")
    blockers = erase_blockers(customer)
    if blockers:
        raise PrivacyError("Data belum bisa dihapus: " + "; ".join(blockers) + ".")
    orders = _orders_of(customer)
    numbers = [n for n in orders.values_list("external_order_id", flat=True) if n]
    order_ids = list(orders.values_list("pk", flat=True))
    files = ImportedFile.objects.filter(store=store, kind=ImportedFile.ORDERS, pk__in=ImportedRow.objects.filter(
        file__store=store, reference__in=numbers).values("file_id")).exclude(file="").count()
    code, email = code_name(store, customer.phone, customer.name), customer.email
    cleared = _clear_orders(store, orders.model.objects.filter(pk__in=order_ids))
    for model in (Quote, SalesOrder, RecurringInvoice):
        model.objects.filter(store=store, customer=customer).update(buyer_name=code, company_name="", buyer_npwp="",
            phone="", address="", notes="")
    InvoiceHandover.objects.filter(store=store, customer=customer).update(party_name=code, received_by="", note="")
    drafts = [d.pk for d in InvoiceDraft.objects.filter(store=store).only("pk", "data")
        if str(customer.pk) in [str(v) for v in (d.data or {}).get("customer_id") or []]]
    InvoiceDraft.objects.filter(pk__in=drafts).delete()
    sent = EmailBroadcastRecipient.objects.filter(broadcast__store=store)
    sent = sent.filter(Q(customer=customer) | Q(email__iexact=email)) if email else sent.filter(customer=customer)
    sent.filter(sent_at__isnull=True).delete()
    for row in sent:
        EmailBroadcastRecipient.objects.filter(pk=row.pk).update(email=f"dihapus-{row.pk}@invalid.invalid")
    if email:
        CommerceSession.objects.filter(store=store, recovery_email__iexact=email).update(recovery_email="")
        GiftCard.objects.filter(store=store, recipient_email__iexact=email).update(recipient_email="")
    if customer.channel_buyer:
        _clear_buyers([customer.channel_buyer])
    _clear_card(customer)
    # No name, phone or email here: the activity log can never be edited.
    AuditLog.objects.create(store=store, actor=actor, action="customer.erased", object_type="Customer",
        object_id=str(customer.pk), details={"orders": cleared, "drafts": len(drafts), "files_left": files})
    return {"orders": cleared, "files": files}
