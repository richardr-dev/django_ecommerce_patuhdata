"""A platform partner (superuser) opening a client's company to help it onboard.

The partner is not a member of the company, so ``_staff_store`` would refuse the books. Opening access adds a
``StoreStaff`` row with a reason, logged in the company's own audit log and in the platform log, so the client
can see who helped and why; closing it removes the row. Everything the partner then does is recorded under
the partner's own name like any staff member's work.
"""
from django.db import transaction

from . import platform_log
from .audit import log as audit_log
from .models import StoreStaff

ACCESS_KINDS = {"accountant": "Lihat saja (tidak bisa mengubah)", "admin": "Bantu isi data (admin)"}


class PartnerAccessError(Exception):
    pass


def has_access(user, store):
    return StoreStaff.objects.filter(store=store, user=user).exists()


def is_partner_visit(user, store):
    """A superuser, or a reseller partner's member in one of its clients, working in a company that is not their
    own: the back office shows a banner."""
    from .resellers import partner_of
    if not store or store.owner_id == user.pk:
        return False
    if getattr(user, "is_superuser", False):
        return True
    partner = partner_of(user)
    return bool(partner and store.reseller_id == partner.pk)


@transaction.atomic
def open_access(store, partner, role, reason):
    from .resellers import may_see
    if not may_see(partner, store):
        raise PartnerAccessError("Hanya akun partner platform, atau partner yang memegang klien ini, yang bisa "
            "membuka perusahaan klien.")
    if store.owner_id == partner.pk:
        raise PartnerAccessError("Anda pemilik perusahaan ini.")
    if role not in ACCESS_KINDS:
        raise PartnerAccessError("Pilih jenis akses.")
    reason = (reason or "").strip()
    if len(reason) < 5:
        raise PartnerAccessError("Tulis alasan membuka perusahaan ini (minimal 5 huruf), mis. bantu impor produk.")
    row, _created = StoreStaff.objects.update_or_create(store=store, user=partner, defaults={"role": role})
    if hasattr(row, "sites"):
        row.sites.clear()
    audit_log(store, partner, "partner.access_opened", store, role=ACCESS_KINDS[role], reason=reason[:300])
    platform_log.log(partner, "partner.access_opened", "store", store.name,
        changes={"akses": ["", ACCESS_KINDS[role]], "alasan": ["", reason[:300]]}, store=store)
    return row


@transaction.atomic
def close_access(store, partner):
    deleted, _ = StoreStaff.objects.filter(store=store, user=partner).delete()
    if not deleted:
        return False
    audit_log(store, partner, "partner.access_closed", store)
    platform_log.log(partner, "partner.access_closed", "store", store.name, changes={"akses": ["terbuka", "ditutup"]},
        store=store)
    return True
