"""Reseller partners (2026-12-20, user: "I want to do the partner program", reseller partners).

A reseller partner sells the system and looks after its own clients. Its members sign in to the Konsol partner
like the platform owner, but every page there shows only the companies whose ``Store.reseller`` is their partner:
Ringkasan, Perusahaan, Masa aktif, Pasang perusahaan (a company they install is theirs) and the company page,
where they may edit the company's details, add its users and open it to help (Akses partner). Money and anything
that cannot be undone stays with the platform owner (superuser): plans and prices, bills and payments, trials,
switching a company off, deleting it, the API, the data export, and the platform's own settings.

Commission: ``commission_pct`` of every paid subscription bill of the partner's clients, counted in the month the
bill was paid (``earned``), net of the bill's own discount. The platform owner records each month's payout
(``ResellerPayout``); a month is paid once.
"""
import datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q, Sum
from django.utils import timezone
from django.utils.text import slugify

from . import platform_log
from .models import ResellerMember, ResellerPartner, ResellerPayout, Store

ZERO = Decimal(0)


class ResellerError(Exception):
    """A refusal the page shows as a message."""


def partner_of(user):
    """The active reseller partner this person works for, else None (cached on the user for the request)."""
    if not getattr(user, "is_authenticated", False) or user.is_superuser:
        return None
    if not hasattr(user, "_reseller_partner"):
        member = ResellerMember.objects.filter(user=user, partner__is_active=True).select_related("partner").first()
        user._reseller_partner = member.partner if member else None
    return user._reseller_partner


def is_console(user):
    """May open the Konsol partner: the platform owner, or a member of an active reseller partner."""
    return bool(getattr(user, "is_authenticated", False) and user.is_active
        and (user.is_superuser or partner_of(user) is not None))


def companies(user):
    """The companies this person sees on the Konsol."""
    if getattr(user, "is_superuser", False):
        return Store.objects.all()
    partner = partner_of(user)
    return Store.objects.filter(reseller=partner) if partner else Store.objects.none()


def may_see(user, store):
    return bool(store) and (getattr(user, "is_superuser", False)
        or (partner_of(user) is not None and store.reseller_id == partner_of(user).pk))


# --- partners and members (platform owner only) ---------------------------------------------------------------

def _clean(name, code, commission_pct):
    name = (name or "").strip()
    if not name:
        raise ResellerError("Tulis nama partner.")
    code = slugify(code or name)[:40]
    if not code:
        raise ResellerError("Kode partner hanya huruf, angka dan tanda hubung.")
    try:
        pct = Decimal(str(commission_pct).replace(",", ".").strip() or "0")
    except InvalidOperation:
        raise ResellerError("Komisi harus angka persen, mis. 20.") from None
    if not ZERO <= pct <= 100:
        raise ResellerError("Komisi antara 0 dan 100 persen.")
    return name, code, pct


@transaction.atomic
def save_partner(*, partner=None, name, code="", commission_pct="20", contact_name="", email="", phone="",
        bank_account="", notes="", is_active=True, actor=None):
    name, code, pct = _clean(name, code, commission_pct)
    if ResellerPartner.objects.exclude(pk=partner.pk if partner else None).filter(code=code).exists():
        raise ResellerError(f"Kode {code} sudah dipakai partner lain.")
    email = (email or "").strip().lower()
    if email and ("@" not in email or "." not in email.partition("@")[2]):
        raise ResellerError("Email partner tidak valid.")
    before = ({"nama": partner.name, "komisi": f"{partner.commission_pct}%", "aktif": partner.is_active}
        if partner else {})
    partner = partner or ResellerPartner()
    partner.name, partner.code, partner.commission_pct = name, code, pct
    partner.contact_name, partner.email, partner.phone = contact_name.strip(), email, phone.strip()
    partner.bank_account, partner.notes, partner.is_active = bank_account.strip(), notes.strip(), bool(is_active)
    created = partner.pk is None
    partner.save()
    after = {"nama": name, "komisi": f"{pct}%", "aktif": partner.is_active}
    platform_log.log(actor, "reseller.created" if created else "reseller.updated", "ResellerPartner", name,
        platform_log.diff(before, after) if not created else {k: ["", str(v)] for k, v in after.items()})
    return partner


@transaction.atomic
def add_member(partner, *, name, contact, actor=None):
    """Give a person a Konsol login for ``partner``: ``(user, created, invite_link)``. An existing account is
    reused; a platform owner, or someone already working for another partner, is refused."""
    from .platform_users import PlatformUserError, contact_of
    from .staff_views import invite_link

    name = (name or "").strip()
    if not name:
        raise ResellerError("Tulis nama orangnya.")
    try:
        contact = contact_of(contact)
    except PlatformUserError as problem:
        raise ResellerError(str(problem)) from None
    User = get_user_model()
    user = User.objects.filter(Q(username__iexact=contact) | (Q(email__iexact=contact) if "@" in contact
        else Q(pk__in=[]))).first()
    if user is not None and user.is_superuser:
        raise ResellerError("Itu akun pemilik platform.")
    taken = ResellerMember.objects.filter(user=user).select_related("partner").first() if user else None
    if taken and taken.partner_id != partner.pk:
        raise ResellerError(f"Akun itu sudah bekerja untuk partner {taken.partner.name}.")
    created = user is None
    if created:
        user = User(username=contact, email=contact if "@" in contact else "", first_name=name[:150])
        user.set_unusable_password()
        user.save()
    ResellerMember.objects.get_or_create(partner=partner, user=user)
    platform_log.log(actor, "reseller.member_added", "ResellerPartner", partner.name,
        {"anggota": ["", f"{name} ({contact})"]})
    return user, created, (invite_link(user) if not user.has_usable_password() else None)


@transaction.atomic
def remove_member(partner, user_id, actor=None):
    """Take the Konsol login away. The person's access opened into clients (Akses partner) is closed too."""
    from .models import StoreStaff
    member = ResellerMember.objects.filter(partner=partner, user_id=user_id).select_related("user").first()
    if member is None:
        return False
    opened = StoreStaff.objects.filter(user=member.user, store__reseller=partner).exclude(
        store__owner=member.user)
    closed = opened.count()
    opened.delete()
    member.delete()
    platform_log.log(actor, "reseller.member_removed", "ResellerPartner", partner.name,
        {"anggota": [member.user.get_full_name() or member.user.username, ""], "akses_ditutup": ["", str(closed)]})
    return True


@transaction.atomic
def assign(store, partner, actor=None):
    """Make ``partner`` (or None) the company's reseller."""
    old = store.reseller.name if store.reseller_id else ""
    store.reseller = partner
    store.save(update_fields=["reseller"])
    platform_log.log(actor, "company.reseller_set", "Store", store.name,
        {"partner": [old, partner.name if partner else ""]}, store=store)


# --- commission -----------------------------------------------------------------------------------------------

def _month_bounds(month):
    start = timezone.make_aware(datetime.datetime.combine(month, datetime.time.min))
    nxt = (month.replace(day=28) + datetime.timedelta(days=4)).replace(day=1)
    return start, timezone.make_aware(datetime.datetime.combine(nxt, datetime.time.min))


def paid_bills(partner, month=None):
    from apps.billing.models import SubscriptionInvoice
    bills = SubscriptionInvoice.objects.filter(store__reseller=partner, status="paid", paid_at__isnull=False)
    if month is not None:
        start, end = _month_bounds(month)
        bills = bills.filter(paid_at__gte=start, paid_at__lt=end)
    return bills.select_related("store", "plan").order_by("-paid_at")


def commission_of(partner, amount):
    return (Decimal(amount) * partner.commission_pct / 100).quantize(Decimal(1), rounding=ROUND_HALF_UP)


def months(partner, count=12, today=None):
    """The last ``count`` months, newest first: ``{"month", "bills", "paid_in", "earned", "payout"}``."""
    today = today or timezone.localdate()
    first = today.replace(day=1)
    out = []
    payouts = {p.month: p for p in partner.payouts.all()}
    for back in range(count):
        month = first
        for _ in range(back):
            month = (month - datetime.timedelta(days=1)).replace(day=1)
        bills = paid_bills(partner, month)
        paid_in = bills.aggregate(total=Sum("amount"))["total"] or ZERO
        out.append({"month": month, "bills": bills.count(), "paid_in": paid_in,
            "earned": commission_of(partner, paid_in), "payout": payouts.get(month)})
    return out


def summary(partner, today=None):
    rows = months(partner, today=today)
    unpaid = sum((r["earned"] for r in rows[1:] if r["earned"] and not r["payout"]), ZERO)   # finished months
    clients = Store.objects.filter(reseller=partner)
    return {"clients": clients.count(), "active": clients.filter(is_active=True).count(),
        "this_month": rows[0]["earned"], "unpaid": unpaid, "months": rows,
        "paid_total": partner.payouts.aggregate(total=Sum("amount"))["total"] or ZERO}


@transaction.atomic
def record_payout(partner, *, month, amount, reference, paid_on=None, actor=None, today=None):
    today = today or timezone.localdate()
    try:
        month = datetime.date.fromisoformat(f"{month}-01") if len(str(month)) == 7 else \
            datetime.date.fromisoformat(str(month)).replace(day=1)
    except ValueError:
        raise ResellerError("Pilih bulan komisi.") from None
    if month >= today.replace(day=1):
        raise ResellerError("Komisi dibayar setelah bulannya selesai.")
    if ResellerPayout.objects.filter(partner=partner, month=month).exists():
        raise ResellerError(f"Komisi {month:%m/%Y} sudah dicatat dibayar.")
    reference = (reference or "").strip()
    if len(reference) < 3:
        raise ResellerError("Tulis referensi transfer komisi.")
    earned = commission_of(partner, paid_bills(partner, month).aggregate(total=Sum("amount"))["total"] or ZERO)
    try:
        amount = Decimal(str(amount).replace(".", "").replace(",", "").strip() or earned)
    except InvalidOperation:
        raise ResellerError("Jumlah dibayar harus angka.") from None
    if amount <= 0:
        raise ResellerError("Tidak ada komisi untuk bulan itu.")
    payout = ResellerPayout.objects.create(partner=partner, month=month, earned=earned, amount=amount,
        reference=reference[:120], paid_on=paid_on or today, created_by=actor)
    platform_log.log(actor, "reseller.commission_paid", "ResellerPartner", partner.name,
        {"bulan": ["", f"{month:%m/%Y}"], "jumlah": ["", f"{amount:,.0f}".replace(",", ".")],
         "referensi": ["", reference[:120]]})
    return payout
