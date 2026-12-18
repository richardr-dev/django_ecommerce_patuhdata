"""Kasir per outlet: each company has its own cashiers, and each cashier serves one outlet.

A cashier is an ordinary ``StoreStaff`` row of role ``cashier`` with ``outlet`` set. ``sites.allowed`` already
reads that outlet as the person's only location and ``pos.registers_for`` shows only its registers, so a cashier of
Outlet A never sees Outlet B's drawer. This module adds and moves them; the Staf page and the Kasir (POS) page both
call it. Only the owner or an every-site admin manages staff (``staff_views._can_manage``)."""
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import transaction

from apps.catalog.models import Warehouse
from apps.shops.audit import log as audit_log
from apps.shops.models import AuditLog, StoreStaff


class CashierError(ValueError):
    pass


def outlets(store):
    return list(Warehouse.objects.filter(store=store, is_active=True, is_outlet=True).order_by("priority", "id"))


def _outlet(store, value):
    if isinstance(value, Warehouse):
        value = value.pk
    outlet = Warehouse.objects.filter(store=store, is_active=True, is_outlet=True,
        pk=value if str(value or "").isdigit() else 0).first()
    if outlet is None:
        raise CashierError("Pilih outlet tempat kasir ini bekerja.")
    return outlet


def by_outlet(store):
    """[{outlet, registers, cashiers}] for every active outlet, and the cashiers with no outlet (they would see every
    register, so the page warns about them)."""
    from apps.shops.staff_views import may_set_password

    from .models import PosRegister
    members = list(StoreStaff.objects.filter(store=store, role="cashier").select_related("user", "outlet")
        .order_by("user__first_name", "user__username"))
    for member in members:
        member.password_ok = may_set_password(store, member.user)
    registers = {}
    for register in PosRegister.objects.filter(store=store, is_active=True).order_by("code"):
        registers.setdefault(register.outlet_id, []).append(register)
    rows = [{"outlet": outlet, "registers": registers.get(outlet.pk, []),
        "cashiers": [m for m in members if m.outlet_id == outlet.pk]} for outlet in outlets(store)]
    known = {row["outlet"].pk for row in rows}
    loose = [m for m in members if m.outlet_id not in known]
    return rows, loose


def set_outlet(store, member, outlet, *, actor):
    """Pin ``member`` (a cashier) to ``outlet``. Their location list is cleared: the outlet is their one site."""
    if member.store_id != store.pk:
        raise CashierError("Staf tidak ditemukan.")
    if member.role != "cashier":
        raise CashierError("Outlet hanya diatur untuk peran Kasir.")
    outlet = _outlet(store, outlet)
    member.outlet = outlet
    member.save(update_fields=["outlet"])
    member.sites.clear()
    member.user.__dict__.pop("_site_members", None)
    audit_log(store, actor, "staff.outlet_changed", member.user, outlet=outlet.name)
    return outlet


def add_cashier(store, *, name, contact, outlet, password="", actor):
    """A new cashier of ``outlet``: the account is made (or an existing one added) with role Kasir. With a password
    the account can sign in at once; without one the caller shows the invite link. Returns (member, created)."""
    from django.contrib.auth.password_validation import validate_password

    from apps.shops.staff_views import _find_user, may_set_password, parse_contact
    name = (name or "").strip()
    if not name:
        raise CashierError("Isi nama kasir.")
    try:
        contact = parse_contact(contact)
    except ValidationError as error:
        raise CashierError(" ".join(error.messages)) from None
    outlet = _outlet(store, outlet)
    user = _find_user(contact)
    if user is not None:
        if user.id == store.owner_id:
            raise CashierError("Itu akun pemilik perusahaan.")
        current = StoreStaff.objects.filter(store=store, user=user).first()
        if current and current.role != "cashier":
            raise CashierError(f"{user.get_full_name() or user.username} sudah staf dengan peran "
                f"{current.get_role_display()}. Ubah perannya di Staf & akses.")
        if password and not may_set_password(store, user):
            raise CashierError("Akun ini sudah dipakai di perusahaan lain; ia masuk dengan kata sandinya sendiri. "
                "Kosongkan kata sandi.")
    if password:
        try:
            validate_password(password, user or get_user_model()(username=contact, first_name=name[:150]))
        except ValidationError as error:
            raise CashierError(" ".join(error.messages)) from None
    created = user is None
    with transaction.atomic():
        if created:
            user = get_user_model()(username=contact, email=contact if "@" in contact else "", first_name=name[:150])
            user.set_unusable_password()
            user.save()
        member, _ = StoreStaff.objects.update_or_create(store=store, user=user,
            defaults={"role": "cashier", "outlet": outlet})
        member.sites.clear()
        if password:
            user.set_password(password)
            user.save(update_fields=["password"])
        AuditLog.objects.create(store=store, actor=actor, action="staff.invited", object_type="User",
            object_id=str(user.id), details={"role": "cashier", "new": created, "password_set": bool(password),
                "outlet": outlet.name})
        if password:
            AuditLog.objects.create(store=store, actor=actor, action="staff.password_set", object_type="User",
                object_id=str(user.id), details={})
    return member, created
