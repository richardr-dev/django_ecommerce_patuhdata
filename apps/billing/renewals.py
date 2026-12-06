"""Monthly renewal billing. Before a paid period (or a trial) ends, Lakuin bills the next period
and reminds the seller to pay it; paying extends the plan from where it ended.

Payment stays one click (QRIS, virtual account, e-wallet or card on DOKU's page) rather than an
automatic card charge, because most Indonesian sellers pay without a card and charging a saved
card needs DOKU's recurring product approved for the platform."""
import logging
import math
from datetime import timedelta

from django.conf import settings
from django.core.mail import send_mail
from django.db import IntegrityError, transaction
from django.urls import reverse
from django.utils import timezone

from apps.shops.dates import tgl
from apps.shops.models import AuditLog
from apps.shops.tenancy import platform_url

from .models import Subscription, SubscriptionInvoice
from .plans import plan_amount

logger = logging.getLogger(__name__)

# Days before the period end (negative: after it) at which a reminder goes out.
REMINDER_DAYS = [7, 3, 1, 0, -3]
STALE_AFTER_DAYS = 30


class RenewalError(Exception):
    pass


def pending_renewal(store):
    return store.subscription_invoices.filter(kind="renewal", status="pending").order_by(
        "-due_at").select_related("plan").first()


def _renewal_for(subscription):
    """The pending renewal bill for this period, created on first call."""
    plan, months = subscription.plan, subscription.renew_months
    extra = subscription.extra_outlets if plan.extra_outlet_price else 0
    amount = plan_amount(plan, months, extra) if plan.price_for(months) else (
        plan.price_monthly * months + (plan.extra_outlet_price or 0) * extra * months)
    if amount <= 0:
        return None
    try:
        with transaction.atomic():
            invoice, created = SubscriptionInvoice.objects.get_or_create(
                store=subscription.store, kind="renewal", due_at=subscription.current_period_end,
                defaults={"plan": plan, "months": months, "amount": amount,
                    "extra_outlets": extra, "provider": settings.PAYMENT_PROVIDER})
    except IntegrityError:  # created by a concurrent worker
        invoice, created = SubscriptionInvoice.objects.get(store=subscription.store,
            kind="renewal", due_at=subscription.current_period_end), False
    if created:
        from .referrals import apply_rewards
        apply_rewards(invoice)
        AuditLog.objects.create(store=subscription.store, action="billing.renewal_billed",
            object_type="SubscriptionInvoice", object_id=str(invoice.id),
            details={"plan": plan.code, "months": months, "amount": str(invoice.amount),
                "discount": str(invoice.discount)})
    return invoice if invoice.status == "pending" else None


def _recipients(store):
    return sorted({address for address in (store.owner.email, store.support_email) if address})


def send_reminder(invoice, days_left):
    store = invoice.store
    recipients = _recipients(store)
    if not recipients:
        return False
    when = (f"berakhir dalam {days_left} hari" if days_left > 0 else
        "berakhir hari ini" if days_left == 0 else f"sudah berakhir {-days_left} hari lalu")
    trial = not store.subscription_invoices.filter(status="paid").exists()
    subject = (f"{store.name}: masa coba {settings.PLATFORM_NAME} {when}" if trial else
        f"{store.name}: paket {invoice.plan.name} {when}")
    link = platform_url(reverse("merchant-billing") + f"?store={store.id}")
    body = (f"Halo,\n\n{'Masa coba gratis' if trial else 'Paket ' + invoice.plan.name} toko "
        f"{store.name} {when} ({tgl(invoice.due_at)}).\n\n"
        f"Tagihan {invoice.get_months_display()} paket {invoice.plan.name}: "
        f"Rp{invoice.amount:,.0f}".replace(",", ".") + "\n"
        f"Bayar dengan QRIS, virtual account, e-wallet, atau kartu:\n{link}\n\n"
        "Masa aktif baru dihitung dari akhir periode sekarang, jadi tidak ada hari yang hilang. "
        "Bila tidak diperpanjang, toko tetap tampil tetapi produk baru belum bisa ditambahkan.\n\n"
        f"Matikan perpanjangan otomatis kapan saja di menu Langganan.\n\n{settings.PLATFORM_NAME}"
        f" · {settings.PLATFORM_COMPANY_NAME}")
    try:
        send_mail(subject, body, settings.DEFAULT_FROM_EMAIL, recipients)
    except Exception:  # an unreachable mail server must not stop renewals for other stores
        logger.exception("renewal reminder email failed for store %s", store.pk)
        return False
    return True


def run_renewals(now=None):
    """Bill upcoming renewals, send due reminders, retire stale bills. Returns reminders sent."""
    now = now or timezone.now()
    sent = 0
    window_start = now - timedelta(days=1 - min(REMINDER_DAYS))
    subscriptions = Subscription.objects.filter(auto_renew=True, plan__price_monthly__gt=0,
        current_period_end__isnull=False, current_period_end__gt=window_start,
        current_period_end__lte=now + timedelta(days=settings.RENEWAL_NOTICE_DAYS),
        store__is_active=True).select_related("store__owner", "plan")
    for subscription in subscriptions:
        invoice = _renewal_for(subscription)
        if invoice is None:
            continue
        remaining = subscription.current_period_end - now
        due_count = sum(1 for day in REMINDER_DAYS if remaining <= timedelta(days=day))
        hours = remaining.total_seconds() / 3600
        days_left = math.ceil(hours / 24) if hours > 0 else -math.ceil(-hours / 24)
        if invoice.reminders_sent < due_count and send_reminder(invoice, days_left):
            SubscriptionInvoice.objects.filter(id=invoice.id).update(reminders_sent=due_count)
            sent += 1
    SubscriptionInvoice.objects.filter(kind="renewal", status="pending",
        due_at__lt=now - timedelta(days=STALE_AFTER_DAYS)).update(status="cancelled")
    return sent


def open_payment_page(invoice, user):
    """Where the company pays a pending bill: our own payment page (bank virtual account, or DOKU's page for
    other methods from there). Returns its URL."""
    from .payment_page import PaymentPageError, _ready, page_url

    try:
        _ready(invoice)
    except PaymentPageError as error:
        raise RenewalError(str(error)) from None
    return page_url(invoice)
