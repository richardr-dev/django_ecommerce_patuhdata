"""The partner edits a company after install: names, contact, tax identity and the trial end."""
import datetime

from django.db import transaction
from django.utils import timezone

from apps.tax.models import TaxProfile
from apps.tax.services import normalize_npwp

from . import platform_log
from .dates import local_day
from .models import AuditLog
from .trial import set_trial_end


class CompanyError(Exception):
    """A refusal the page shows as a message."""


@transaction.atomic
def update_company(store, *, name, support_email="", support_phone="", legal_name="", npwp="", address="",
        taxpayer_type="company", is_pkp=False, trial_end="", actor=None):
    """Save the company's details. ``trial_end`` is a date (YYYY-MM-DD, ends that evening) or "" for full access."""
    name = (name or "").strip()
    if not name:
        raise CompanyError("Tulis nama perusahaan.")
    old_profile = TaxProfile.objects.filter(store=store).first()
    before = {"nama": store.name, "email_kontak": store.support_email, "whatsapp_kontak": store.support_phone,
        "nama_badan": old_profile.legal_name if old_profile else "", "npwp": old_profile.npwp if old_profile else "",
        "alamat": old_profile.address if old_profile else "", "jenis_wp": old_profile.taxpayer_type if old_profile else "",
        "pkp": bool(old_profile and old_profile.is_pkp)}
    try:
        npwp = normalize_npwp(npwp)
    except ValueError as problem:
        raise CompanyError(str(problem)) from None
    if is_pkp and not npwp:
        raise CompanyError("PKP wajib punya NPWP.")
    if taxpayer_type not in dict(TaxProfile.TAXPAYER_TYPES):
        raise CompanyError("Jenis wajib pajak tidak dikenal.")
    end = None
    if trial_end:
        try:
            day = datetime.date.fromisoformat(trial_end)
        except ValueError:
            raise CompanyError("Tanggal akhir uji coba tidak valid.") from None
        end = timezone.make_aware(datetime.datetime.combine(day, datetime.time(23, 59, 59)))
    store.name = name[:160]
    store.support_email = (support_email or "").strip()
    store.support_phone = (support_phone or "").strip()[:30]
    store.save(update_fields=["name", "support_email", "support_phone"])
    profile = TaxProfile.objects.filter(store=store).first() or TaxProfile(store=store)
    profile.legal_name, profile.npwp, profile.address = (legal_name or "").strip(), npwp, (address or "").strip()
    profile.taxpayer_type, profile.is_pkp = taxpayer_type, bool(is_pkp)
    profile.save()
    if end != store.trial_ends_at and (end is None or store.trial_ends_at is None
            or local_day(end) != store.trial_ends_at.astimezone(timezone.get_current_timezone()).date()):
        set_trial_end(store, end, actor)
    after = {"nama": store.name, "email_kontak": store.support_email, "whatsapp_kontak": store.support_phone,
        "nama_badan": profile.legal_name, "npwp": profile.npwp, "alamat": profile.address,
        "jenis_wp": profile.taxpayer_type, "pkp": profile.is_pkp}
    changes = platform_log.diff(before, after)
    if changes:
        platform_log.log(actor, "company.updated", "Store", store.name, changes, store=store)
    AuditLog.objects.create(store=store, actor=actor, action="store.edited_by_partner", object_type="Store",
        object_id=str(store.pk), details={"name": store.name})
    return store


# ---------------------------------------------------------------------------
# Status, switch off / on, delete
# ---------------------------------------------------------------------------

STATUSES = [("trial", "Uji coba"), ("paid", "Berlangganan"), ("full", "Akses penuh"), ("locked", "Terkunci"),
    ("inactive", "Nonaktif")]


def status(store, trial=None):
    """``(key, label)`` of what the company can do now: nonaktif (switched off by the partner), terkunci (trial or
    paid period ended), uji coba, berlangganan, or akses penuh (no lock date)."""
    from .trial import trial_state
    if not store.is_active:
        return "inactive", "Nonaktif"
    trial = trial if trial is not None else trial_state(store)
    # A paid plan the partner set counts as a subscription before its first invoice is paid (PT Sinar, 2026-12-14),
    # also on a company without a lock date (its period is shown on Masa aktif; it just does not lock).
    sub = getattr(store, "subscription", None)
    on_plan = bool(sub and sub.plan.is_paid and not sub.plan.contact_sales and sub.current_period_end
        and sub.current_period_end > timezone.now())
    if trial is None:
        return ("paid", "Berlangganan") if on_plan else ("full", "Akses penuh")
    if trial["expired"]:
        return "locked", "Terkunci"
    if trial["paid"] or on_plan:
        return "paid", "Berlangganan"
    return "trial", f"Uji coba · {trial['days_left']} hari"


def set_active(store, active, actor=None, reason=""):
    """Switch a company off (nobody but the partner reaches its back office, cash register or storefront) or on.
    Nothing is deleted; switching on again restores everything."""
    if store.is_active == bool(active):
        return store
    store.is_active = bool(active)
    store.save(update_fields=["is_active"])
    action = "company.activated" if active else "company.deactivated"
    changes = {"status": ["nonaktif" if active else "aktif", "aktif" if active else "nonaktif"]}
    if reason:
        changes["alasan"] = ["", reason[:200]]
    platform_log.log(actor, action, "Store", store.name, changes, store=store)
    AuditLog.objects.create(store=store, actor=actor, action=action, object_type="Store", object_id=str(store.pk),
        details={"reason": reason[:200]})
    return store


def records(store):
    """What the company has already recorded. A company with any of these is never deleted (switch it off)."""
    from apps.accounting.models import JournalEntry
    from apps.orders.models import Order
    from apps.tax.models import Invoice
    found = []
    for label, count in (("jurnal", JournalEntry.objects.filter(store=store).count()),
            ("invoice", Invoice.objects.filter(store=store).count()),
            ("pesanan", Order.objects.filter(store=store).count())):
        if count:
            found.append(f"{count} {label}")
    return found


@transaction.atomic
def delete_company(store, *, confirm, actor=None):
    """Delete a company installed by mistake: no journal, invoice or order yet, and the partner typed its code.
    Its organization goes too when it holds no other company; the owner account stays (it may own others)."""
    from django.db.models import ProtectedError
    if (confirm or "").strip() != store.slug:
        raise CompanyError(f"Ketik kode perusahaan “{store.slug}” untuk menghapus.")
    found = records(store)
    if found:
        raise CompanyError(f"{store.name} sudah punya {', '.join(found)}. Perusahaan dengan transaksi tidak "
            "dihapus: nonaktifkan saja.")
    name, organization = store.name, store.organization
    platform_log.log(actor, "company.deleted", "Store", name, {"kode": [store.slug, ""]})
    try:
        from apps.accounting.models import BankAccount
        BankAccount.objects.filter(store=store).delete()   # they protect their ledger account, which goes with the store
        store.delete()
    except ProtectedError as problem:
        raise CompanyError(f"{name} tidak bisa dihapus karena masih dipakai data lain. Nonaktifkan saja.") \
            from problem
    if organization is not None and not organization.stores.exists():
        organization.delete()
    return name
