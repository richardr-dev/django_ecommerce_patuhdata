"""The partner edits one company's subscription: plan, paid-until date, auto-renew, billing period and extra
outlets, or takes the company off any plan (managed by the platform). Every change is written to the platform log."""
import datetime

from django.db import transaction
from django.utils import timezone

from apps.shops import platform_log
from apps.shops.dates import local_day

from .models import Plan, Subscription


class SubscriptionError(Exception):
    """A refusal the page shows as a message."""


def snapshot(store):
    sub = getattr(store, "subscription", None)
    if sub is None:
        return {"plan": "(tanpa paket)", "berlaku_sampai": "", "perpanjang_otomatis": "", "periode_tagihan": "",
            "outlet_tambahan": ""}
    return {"plan": f"{sub.plan.name} ({sub.plan.code})",
        "berlaku_sampai": local_day(sub.current_period_end).isoformat() if sub.current_period_end else "",
        "perpanjang_otomatis": "ya" if sub.auto_renew else "tidak",
        "periode_tagihan": "12 bulan" if sub.renew_months == 12 else "1 bulan",
        "outlet_tambahan": sub.extra_outlets}


@transaction.atomic
def update_subscription(store, *, plan_code, period_end="", auto_renew=True, renew_months=1, extra_outlets=0,
        actor=None, action=None):
    """Set a company's plan and dates. An empty ``plan_code`` removes the subscription (no plan limits)."""
    from apps.shops.trial import follow_paid_period

    before = snapshot(store)
    sub = getattr(store, "subscription", None)
    if not plan_code:
        if sub is not None:
            sub.delete()
        platform_log.log(actor, "subscription.removed", "Subscription", store.name,
            platform_log.diff(before, snapshot(Store_fresh(store))), store=store)
        return None
    plan = Plan.objects.filter(code=plan_code).first()
    if plan is None:
        raise SubscriptionError("Paket tidak ditemukan.")
    if renew_months not in (1, 12):
        raise SubscriptionError("Periode tagihan: 1 atau 12 bulan.")
    try:
        extra_outlets = int(extra_outlets or 0)
    except (TypeError, ValueError):
        raise SubscriptionError("Outlet tambahan harus angka.") from None
    if extra_outlets < 0:
        raise SubscriptionError("Outlet tambahan tidak boleh negatif.")
    if extra_outlets and not plan.extra_outlet_price:
        raise SubscriptionError(f"Paket {plan.name} tidak menjual outlet tambahan.")
    end = None
    if period_end:
        try:
            day = datetime.date.fromisoformat(period_end)
        except ValueError:
            raise SubscriptionError("Tanggal berlaku sampai tidak valid.") from None
        end = timezone.make_aware(datetime.datetime.combine(day, datetime.time(23, 59, 59)))
    if plan.is_paid and not plan.contact_sales and end is None:
        raise SubscriptionError("Paket berbayar perlu tanggal “berlaku sampai”.")
    if sub is None:
        sub = Subscription(store=store, plan=plan)
    sub.plan, sub.current_period_end = plan, end
    sub.auto_renew, sub.renew_months, sub.extra_outlets = bool(auto_renew), renew_months, extra_outlets
    sub.save()
    if end is not None:
        follow_paid_period(store, end)   # the lock date of a company on a trial or a paid period follows
    store.refresh_from_db()
    platform_log.log(actor, action or ("subscription.created" if not before["berlaku_sampai"] and before["plan"].startswith(
        "(") else "subscription.updated"), "Subscription", store.name,
        platform_log.diff(before, snapshot(Store_fresh(store))), store=store)
    return sub


def Store_fresh(store):
    from apps.shops.models import Store
    return Store.objects.get(pk=store.pk)


# ---------------------------------------------------------------------------
# Upgrade / downgrade: one click from the company page
# ---------------------------------------------------------------------------

def tier(plan):
    """Where a plan sits in the ladder: the order of Paket & harga (``sort_order``), then price. None (no plan,
    managed by the platform without limits) is above every plan."""
    if plan is None:
        return (10**6, 0)
    return (plan.sort_order, plan.price_monthly)


def direction(current, target):
    """"upgrade", "downgrade" or "same" from ``current`` to ``target`` (either may be None = no plan)."""
    if (current.pk if current else None) == (target.pk if target else None):
        return "same"
    return "upgrade" if tier(target) > tier(current) else "downgrade"


def usage(store):
    """What the company uses now, against which a plan's limits are read."""
    from apps.catalog.models import Product, Warehouse
    return {"products": Product.objects.filter(store=store, is_active=True).count(),
        "channels": store.sales_channels.count(),
        "outlets": Warehouse.objects.filter(store=store, is_outlet=True, is_active=True).count(),
        "custom_domain": bool(store.domain)}


def impacts(store, target, used=None):
    """What changes for the company on ``target`` (a Plan or None): what it gains and what it loses or exceeds.
    ``[(kind, text)]`` with kind "gain", "loss" or "over" (over a limit: nothing is deleted, adding more is
    refused until it is back under)."""
    sub = getattr(store, "subscription", None)
    current = sub.plan if sub else None
    used = used or usage(store)
    out = []
    if target is None:
        return [("gain", "Tanpa batas paket: dikelola platform, tidak ada tagihan.")]

    def has(plan, field, default=True):
        return default if plan is None else getattr(plan, field)
    if target.full_books and not has(current, "full_books"):
        out.append(("gain", "Akuntansi lengkap terbuka: pembelian, kas & bank, buku besar, laporan keuangan, pajak."))
    if not target.full_books and has(current, "full_books"):
        out.append(("loss", ("Akuntansi lengkap terkunci: pembelian, kas & bank, buku besar, laporan keuangan dan pajak "
            "tidak bisa dibuka (data tetap tersimpan).")))
    if target.allow_payout_reconciliation and not has(current, "allow_payout_reconciliation"):
        out.append(("gain", "Rekonsiliasi pencairan dana terbuka."))
    if not target.allow_payout_reconciliation and has(current, "allow_payout_reconciliation"):
        out.append(("loss", "Rekonsiliasi pencairan dana tidak tersedia."))
    if used["custom_domain"] and not target.allow_custom_domain:
        out.append(("loss", f"Domain sendiri ({store.domain}) tidak dilayani lagi."))
    for field, key, what in (("max_products", "products", "produk aktif"), ("max_channels", "channels", "toko marketplace")):
        limit = getattr(target, field)
        if limit is not None and used[key] > limit:
            out.append(("over", f"{used[key]} {what}, paket ini memuat {limit}: yang ada tetap, menambah ditolak."))
    outlets = target.included_outlets
    extra = sub.extra_outlets if sub and target.extra_outlet_price else 0
    if outlets is not None and used["outlets"] > outlets + extra:
        out.append(("over", f"{used['outlets']} outlet aktif, paket ini memuat {outlets + extra}."))
    if sub and sub.extra_outlets and not target.extra_outlet_price:
        out.append(("loss", f"{sub.extra_outlets} outlet tambahan dilepas: paket ini tidak menjual outlet tambahan."))
    return out


def change_plan(store, plan_code, *, actor=None):
    """Move a company to another plan (``""`` = no plan). The paid period carries over; moving onto a paid plan
    without one starts a period from today (a month, or a year when billed yearly). Returns the direction."""
    from .plans import PERIOD_DAYS
    sub = getattr(store, "subscription", None)
    current = sub.plan if sub else None
    target = Plan.objects.filter(code=plan_code).first() if plan_code else None
    if plan_code and target is None:
        raise SubscriptionError("Paket tidak ditemukan.")
    way = direction(current, target)
    if way == "same":
        raise SubscriptionError("Perusahaan ini sudah di paket itu.")
    months = sub.renew_months if sub else 1
    end = sub.current_period_end if sub else None
    if target is not None and target.is_paid and not target.contact_sales and (end is None or end <= timezone.now()):
        end = timezone.now() + datetime.timedelta(days=PERIOD_DAYS[months])
    if target is not None and not target.is_paid:
        end = None
    update_subscription(store, plan_code=plan_code, period_end=end.astimezone(timezone.get_current_timezone())
        .date().isoformat() if end else "", auto_renew=sub.auto_renew if sub else True, renew_months=months,
        extra_outlets=(sub.extra_outlets if sub and target is not None and target.extra_outlet_price else 0),
        actor=actor, action=f"subscription.{way}d" if target is not None else "subscription.removed")
    return way


def invoices(store, limit=12):
    """The company's subscription bills, newest first, for the Konsol company page."""
    from .models import SubscriptionInvoice
    return list(SubscriptionInvoice.objects.filter(store=store).select_related("plan").order_by("-created_at")[:limit])


def bill_next(store, *, actor=None):
    """Make the next period's renewal bill now (the worker makes it ``RENEWAL_NOTICE_DAYS`` before the end by itself),
    so it can be sent before the reminder or paid by transfer. Returns the open bill; the same one on a second press."""
    from .renewals import _renewal_for, pending_renewal
    sub = getattr(store, "subscription", None)
    if sub is None or not sub.plan.is_paid or sub.current_period_end is None:
        raise SubscriptionError("Perusahaan ini belum di paket berbayar dengan tanggal berlaku.")
    existing = pending_renewal(store)
    if existing is not None:
        return existing
    invoice = _renewal_for(sub)
    if invoice is None:
        raise SubscriptionError("Harga paket ini belum diatur, jadi tagihan tidak bisa dibuat.")
    platform_log.log(actor, "subscription.billed", "SubscriptionInvoice", store.name,
        {"tagihan": [None, f"{invoice.plan.name} · {invoice.months} bulan · Rp{invoice.amount:,.0f}".replace(",", ".")]},
        store=store)
    return invoice


@transaction.atomic
def record_transfer(store, invoice_id, *, reference="", actor=None):
    """A bill the company paid by bank transfer to the partner: settled exactly as a payment-page payment
    (``services.mark_invoice_paid``: the period extends from the current end, a locked company opens again).
    ``reference`` (the transfer's note or bank reference) is kept in both logs."""
    from apps.shops.models import AuditLog

    from .models import SubscriptionInvoice
    from .services import mark_invoice_paid
    invoice = SubscriptionInvoice.objects.select_for_update().filter(store=store, pk=invoice_id).first()
    if invoice is None:
        raise SubscriptionError("Tagihan tidak ditemukan.")
    if invoice.status != "pending":
        raise SubscriptionError("Tagihan ini tidak sedang menunggu pembayaran.")
    if invoice.kind == "outlets":
        raise SubscriptionError("Tagihan outlet dibayar lewat halaman pembayaran.")
    reference = (reference or "").strip()[:80]
    if len(reference) < 3:
        raise SubscriptionError("Tulis referensi transfer (mis. tanggal dan bank), agar bisa dicocokkan nanti.")
    before = snapshot(store)
    problem = mark_invoice_paid(invoice.id, amount=invoice.amount)
    if problem:
        raise SubscriptionError(problem)
    invoice.refresh_from_db()
    AuditLog.objects.create(store=store, actor=actor, action="billing.paid_by_transfer",
        object_type="SubscriptionInvoice", object_id=str(invoice.id),
        details={"amount": str(invoice.amount), "reference": reference,
            "period_end": invoice.period_end.isoformat() if invoice.period_end else ""})
    changes = platform_log.diff(before, snapshot(Store_fresh(store)))
    changes["transfer"] = [None, f"Rp{invoice.amount:,.0f} · {reference}".replace(",", ".")]
    platform_log.log(actor, "subscription.paid_by_transfer", "SubscriptionInvoice", store.name, changes, store=store)
    return invoice


def add_months(day, months):
    """``day`` plus whole calendar months, the day of month kept where the month has it (31 Jan + 1 → 28/29 Feb)."""
    import calendar
    month_index = day.month - 1 + months
    year, month = day.year + month_index // 12, month_index % 12 + 1
    return day.replace(year=year, month=month, day=min(day.day, calendar.monthrange(year, month)[1]))


def period_for(start, months):
    """``(start, end)`` aware datetimes of a paid period that starts on the date ``start`` and runs whole calendar
    months: 1 Jan 2027 for 12 months is 1 Jan 2027 00:00 up to 31 Dec 2027 23:59:59 (local time)."""
    tz = timezone.get_current_timezone()
    first = timezone.make_aware(datetime.datetime.combine(start, datetime.time.min), tz)
    last_day = add_months(start, months) - datetime.timedelta(days=1)
    return first, timezone.make_aware(datetime.datetime.combine(last_day, datetime.time(23, 59, 59)), tz)


@transaction.atomic
def record_paid_period(store, *, plan_code, start, months, amount, reference="", auto_renew=True, actor=None):
    """A period the company paid the partner directly (bank transfer), recorded with the day its use starts: a year
    paid now and used from 1 Jan runs 1 Jan – 31 Dec. The plan's end moves to that period's end and the lock date
    follows it (the company keeps working until then, also between today and the start); open bills are
    cancelled; the next renewal bill comes ``RENEWAL_NOTICE_DAYS`` before the new end. Returns the paid bill."""
    from decimal import Decimal, InvalidOperation

    from apps.shops.models import AuditLog
    from apps.shops.trial import follow_paid_period

    from .models import SubscriptionInvoice
    from .referrals import invoice_paid
    plan = Plan.objects.filter(code=plan_code).first()
    if plan is None or not plan.is_paid or plan.contact_sales:
        raise SubscriptionError("Pilih paket berbayar.")
    if months not in (1, 12):
        raise SubscriptionError("Lama berlangganan: 1 atau 12 bulan.")
    if isinstance(start, str):
        try:
            start = datetime.date.fromisoformat(start)
        except ValueError:
            raise SubscriptionError("Tanggal mulai tidak valid.") from None
    if start is None:
        raise SubscriptionError("Isi tanggal mulai berlaku.")
    today = timezone.localdate()
    if not (today - datetime.timedelta(days=366) <= start <= today + datetime.timedelta(days=366)):
        raise SubscriptionError("Tanggal mulai paling jauh satu tahun dari hari ini.")
    try:
        from apps.orders.forms import (
            typed_amount,  # 3.600.000 / Rp 3.600.000 / 3600000.00, as people type it
        )
        paid = Decimal(typed_amount(str(amount)) or "0")
    except InvalidOperation:
        paid = Decimal(0)
    if paid <= 0:
        raise SubscriptionError("Isi jumlah yang dibayar.")
    reference = (reference or "").strip()[:80]
    if len(reference) < 3:
        raise SubscriptionError("Tulis referensi transfer (mis. tanggal dan bank), agar bisa dicocokkan nanti.")
    first, end = period_for(start, months)
    before = snapshot(store)
    now = timezone.now()
    invoice = SubscriptionInvoice.objects.create(store=store, plan=plan, months=months, amount=paid, kind="manual",
        provider="transfer", payment_reference=reference, status="paid", paid_at=now, period_start=first,
        period_end=end)
    sub = Subscription.objects.select_for_update().filter(store=store).first() or Subscription(store=store, plan=plan)
    sub.plan, sub.current_period_end, sub.renew_months, sub.auto_renew = plan, end, months, bool(auto_renew)
    if not plan.extra_outlet_price:
        sub.extra_outlets = 0
    sub.save()
    follow_paid_period(store, end)
    SubscriptionInvoice.objects.filter(store=store, status="pending").exclude(kind="outlets").update(status="cancelled")
    invoice_paid(invoice)
    AuditLog.objects.create(store=store, actor=actor, action="billing.period_recorded",
        object_type="SubscriptionInvoice", object_id=str(invoice.id),
        details={"plan": plan.code, "months": months, "amount": str(paid), "reference": reference,
            "start": first.isoformat(), "end": end.isoformat()})
    changes = platform_log.diff(before, snapshot(Store_fresh(store)))
    changes["pembayaran"] = [None, f"Rp{paid:,.0f} · {months} bulan mulai {start:%d/%m/%Y} · {reference}".replace(",", ".")]
    platform_log.log(actor, "subscription.period_recorded", "SubscriptionInvoice", store.name, changes, store=store)
    return invoice
