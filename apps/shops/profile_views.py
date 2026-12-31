"""Profil saya: every person's own page (2026-12-31, user: "every users can see their own profile").

Name, contact email and password, and what the companies they work for let them open. People of the back office see it
inside the shell; a cashier, a reseller or a platform admin without a company sees the same page on its own, because
they have no back-office menu. Changing the email or the password asks for the present password: an open, unattended
screen must not be enough to take the account."""
from django.contrib import messages
from django.contrib.auth import get_user_model, update_session_auth_hash
from django.contrib.auth.decorators import login_required
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db.models import Q
from django.shortcuts import redirect, render

from config.ratelimit import rate_limit

from . import rls, two_factor
from .models import Store, StoreStaff


class ProfileError(ValueError):
    pass


def save_details(user, *, name, email, password):
    """Name and contact email. The sign-in name stays as it is. Returns the names of the fields that changed."""
    name, email = " ".join((name or "").split()), (email or "").strip().lower()
    if not name:
        raise ProfileError("Isi nama Anda.")
    if len(name) > 150:
        raise ProfileError("Nama maksimal 150 karakter.")
    changed = []
    if name != user.get_full_name():
        user.first_name, user.last_name = name, ""
        changed += ["first_name", "last_name"]
    if email != user.email.lower():
        if not user.check_password(password or ""):
            raise ProfileError("Untuk mengganti email, isi kata sandi Anda sekarang dengan benar.")
        if email:
            try:
                validate_email(email)
            except ValidationError:
                raise ProfileError("Email tidak valid.") from None
            if get_user_model().objects.filter(Q(username__iexact=email) | Q(email__iexact=email)).exclude(
                    pk=user.pk).exists():
                raise ProfileError("Email ini tidak bisa dipakai.")
        elif "@" in user.username:                     # a WhatsApp sign-in name needs no email
            raise ProfileError("Isi email Anda.")
        user.email = email
        changed.append("email")
    if changed:
        user.save(update_fields=changed)
    return changed


def change_password(request, *, current, new, again):
    """A new password for the person themselves. Their other sessions end; this one stays."""
    user = request.user
    if not user.check_password(current or ""):
        raise ProfileError("Kata sandi sekarang salah.")
    if new != again:
        raise ProfileError("Kedua kata sandi baru tidak sama.")
    try:
        validate_password(new, user)
    except ValidationError as error:
        raise ProfileError(" ".join(error.messages)) from None
    user.set_password(new)
    user.save(update_fields=["password"])
    update_session_auth_hash(request, user)


def _companies(user):
    """Where this person works: company, role in words, locations and how many pages are open."""
    from . import staff_menus
    from .permissions import ROLE_LABELS
    rows = [{"store": store, "role": "Pemilik", "sites": "Semua lokasi", "pages": "Semua halaman"}
        for store in Store.objects.filter(owner=user).order_by("name")]
    for member in StoreStaff.objects.filter(user=user).exclude(store__owner=user).select_related("store",
            "outlet").prefetch_related("sites").order_by("store__name"):
        places = [w.name for w in member.sites.all()] or ([member.outlet.name] if member.outlet else [])
        cashier = member.role == "cashier"
        rows.append({"store": member.store, "role": ROLE_LABELS.get(member.role, member.role),
            "sites": ", ".join(places) or "Semua lokasi", "cashier": cashier,
            "pages": "Layar kasir" if cashier else staff_menus.label(member.store, member)})
    return rows


@login_required(login_url="/login/")
@rate_limit("profile", limit=20, window=900)
def merchant_profile(request):
    from apps.pos.hosts import is_pos_host

    from .audit import log
    user = request.user
    companies = _companies(user)
    alone = is_pos_host(request) or all(row.get("cashier") for row in companies)     # no company, or a cashier only
    store = None
    if not alone:
        from apps.orders.views import _staff_store
        store = _staff_store(request)
        alone = any(row.get("cashier") and row["store"] == store for row in companies)
    if request.method == "POST":
        action = request.POST.get("action")
        done = ""
        try:
            if action == "details":
                if save_details(user, name=request.POST.get("name"), email=request.POST.get("email"),
                        password=request.POST.get("password")):
                    done, event = "Profil disimpan.", "staff.profile_changed"
            elif action == "password":
                change_password(request, current=request.POST.get("current"), new=request.POST.get("new") or "",
                    again=request.POST.get("again") or "")
                done, event = "Kata sandi diganti. Perangkat lain yang masih masuk sudah dikeluarkan.", \
                    "staff.password_changed"
        except ProfileError as error:
            messages.error(request, str(error))
        else:
            if done:
                messages.success(request, done)
                with rls.companies([row["store"].pk for row in companies]):
                    for row in companies:
                        log(row["store"], user, event, user)
        return redirect("merchant-profile")
    context = {"companies": companies, "full_name": user.get_full_name() or user.username,
        "two_step": two_factor.active_for(user)}
    if alone:
        cashier = bool(companies)
        return render(request, "registration/profile.html", {**context, "back": "/kasir/" if cashier else "/platform/",
            "console": not cashier})
    from apps.orders.views import _merchant_context

    from . import staff_menus
    return render(request, "merchant/profile.html", _merchant_context(request, store, **context,
        open_pages=staff_menus.open_pages(user, store)))
