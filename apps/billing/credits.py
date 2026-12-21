"""Document-reading credits: the premium meter behind "Baca tagihan otomatis" (OCR).

One credit reads one page. A company gets credits two ways: its plan's monthly allowance
(``Plan.document_credits_monthly``, granted lazily on the first look in a month) and packs the platform partner
records on Konsol partner (``add``: purchase or grant, never lapse). Pages read use the monthly allowance first;
what is left of it lapses when the next month's arrives, bought credits stay.

Every movement is a ``CreditEntry`` (append-only); the balance is their sum. ``charge`` takes the credits
before the provider is called (row lock on the company, so two readers cannot both spend the last credit) and
``refund`` gives them back when the read fails.
"""
from django.db import IntegrityError, transaction
from django.db.models import Sum
from django.utils import timezone

from apps.shops.models import Store

from .models import CreditEntry

MAX_ADD = 100_000
LOW_MIN = 5


class CreditError(ValueError):
    pass


class NoCredit(CreditError):
    pass


def allowance(store):
    subscription = getattr(store, "subscription", None)
    plan = subscription.plan if subscription else None
    return plan.document_credits_monthly if plan else 0


def _month(today=None):
    return (today or timezone.localdate()).strftime("%Y-%m")


def _sum(store, **filters):
    return CreditEntry.objects.filter(store=store, **filters).aggregate(total=Sum("amount"))["total"] or 0


def _monthly_left(store, grant):
    """What is unused of a monthly grant: uses since it draw it first."""
    used = -_sum(store, kind__in=("use", "refund"), created_at__gte=grant.created_at)
    return max(0, grant.amount - max(used, 0))


def ensure_monthly(store, today=None):
    """Lapse last month's unused allowance and grant this month's, once per month."""
    month = _month(today)
    if CreditEntry.objects.filter(store=store, kind="monthly", reference=month).exists():
        return
    amount = allowance(store)
    last = CreditEntry.objects.filter(store=store, kind="monthly").order_by("-created_at").first()
    try:
        with transaction.atomic():
            if last is not None and not CreditEntry.objects.filter(store=store, kind="expire",
                    reference=last.reference).exists():
                left = min(_monthly_left(store, last), max(_sum(store), 0))
                if left:
                    CreditEntry.objects.create(store=store, kind="expire", amount=-left, reference=last.reference,
                        note=f"Sisa kuota bulan {last.reference}")
            if amount:
                CreditEntry.objects.create(store=store, kind="monthly", amount=amount, reference=month,
                    note=f"Kuota paket bulan {month}")
    except IntegrityError:  # another request granted it at the same moment
        pass


def balance(store):
    ensure_monthly(store)
    return _sum(store)


def summary(store):
    """Balance, this month's allowance and what is left of it, and pages read this month."""
    total = balance(store)
    grant = CreditEntry.objects.filter(store=store, kind="monthly", reference=_month()).first()
    start = timezone.localtime().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    used = -_sum(store, kind__in=("use", "refund"), created_at__gte=start)
    return {"balance": total, "allowance": allowance(store), "monthly_left": _monthly_left(store, grant) if grant
        else 0, "used_month": max(used, 0), "premium": bool(total > 0 or allowance(store))}


def history(store, limit=50):
    return list(CreditEntry.objects.filter(store=store).select_related("actor")[:limit])


def charge(store, pages, *, actor=None, reference="", note=""):
    """Take ``pages`` credits now; raises ``NoCredit`` when the balance is short. Returns the entry."""
    if pages <= 0:
        raise CreditError("Jumlah halaman tidak benar.")
    ensure_monthly(store)
    with transaction.atomic():
        Store.objects.select_for_update().filter(pk=store.pk).first()
        left = _sum(store)
        if left < pages:
            raise NoCredit(f"Kredit baca dokumen tidak cukup: perlu {pages}, tersisa {max(left, 0)}. "
                "Hubungi partner Anda untuk menambah kredit.")
        entry = CreditEntry.objects.create(store=store, kind="use", amount=-pages, reference=reference[:80],
            note=note[:200], actor=actor)
    if left - pages < low_mark(store) <= left:
        transaction.on_commit(lambda: notify_low(store, left - pages))
    return entry


def low_mark(store):
    """Below this many credits the owner is told once a month: a fifth of the monthly allowance, at least 5."""
    return max(LOW_MIN, allowance(store) // 5)


def notify_low(store, left):
    """Email the owner and the support address that credits are running out (once per month,
    AuditLog ``credits.low_notice``). Never raises."""
    import logging

    from django.conf import settings
    from django.core.mail import send_mail
    from django.urls import reverse

    from apps.shops.models import AuditLog
    from apps.shops.tenancy import platform_url
    month = _month()
    try:
        if AuditLog.objects.filter(store=store, action="credits.low_notice", details__month=month).exists():
            return False
        recipients = sorted({a for a in (store.owner.email, store.support_email) if a})
        if not recipients:
            return False
        link = platform_url(reverse("merchant-document-scans") + f"?store={store.id}")
        renew = (f"Kuota paket Anda ({allowance(store)} halaman) terisi lagi awal bulan depan. "
            if allowance(store) else "")
        body = (f"Halo,\n\nKredit baca tagihan otomatis perusahaan {store.name} tinggal {max(left, 0)} halaman.\n\n"
            f"{renew}Untuk menambah kredit sekarang, hubungi partner {settings.PLATFORM_NAME} Anda.\n\n"
            f"Lihat pemakaian kredit:\n{link}\n\n{settings.PLATFORM_NAME}")
        send_mail(f"{store.name}: kredit baca tagihan tinggal {max(left, 0)}", body, settings.DEFAULT_FROM_EMAIL,
            recipients)
        AuditLog.objects.create(store=store, action="credits.low_notice", object_type="Store",
            object_id=str(store.pk), details={"month": month, "left": left})
        return True
    except Exception:  # a mail problem must never stop a read
        logging.getLogger(__name__).exception("low credit notice failed for store %s", store.pk)
        return False


def refund(entry, *, note="Gagal dibaca"):
    """Give back what ``charge`` took (once)."""
    if entry is None:
        return None
    if CreditEntry.objects.filter(store=entry.store, kind="refund", reference=f"use-{entry.pk}").exists():
        return None
    return CreditEntry.objects.create(store=entry.store, kind="refund", amount=-entry.amount,
        reference=f"use-{entry.pk}", note=note[:200])


def add(store, amount, *, kind="purchase", reference="", note="", actor=None):
    """A pack the partner sold (``purchase``, needs the payment reference) or a bonus (``grant``)."""
    if kind not in ("purchase", "grant"):
        raise CreditError("Jenis penambahan kredit tidak dikenal.")
    try:
        amount = int(str(amount).replace(".", "").strip())
    except (TypeError, ValueError):
        raise CreditError("Isi jumlah kredit dengan angka.") from None
    if amount <= 0 or amount > MAX_ADD:
        raise CreditError(f"Jumlah kredit 1 sampai {MAX_ADD:,}.".replace(",", "."))
    if kind == "purchase" and len(reference.strip()) < 3:
        raise CreditError("Isi referensi pembayaran untuk kredit yang dibeli.")
    entry = CreditEntry.objects.create(store=store, kind=kind, amount=amount, reference=reference.strip()[:80],
        note=note.strip()[:200], actor=actor)
    from apps.shops.audit import log
    log(store, actor, "credits.added", store, amount=amount, kind=kind, reference=entry.reference)
    return entry
