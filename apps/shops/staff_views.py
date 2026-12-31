"""Staf: the owner (or a store admin) invites people by email or WhatsApp number with a role,
so nobody shares the owner's password. A new person gets a one-time link to set their
password (Django's password-reset token: single use, expires after PASSWORD_RESET_TIMEOUT);
someone who already has a Lakuin account is simply added to the store."""
from django import forms
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model, login, logout
from django.contrib.auth.decorators import login_required
from django.contrib.auth.forms import SetPasswordForm
from django.contrib.auth.tokens import default_token_generator
from django.core.mail import send_mail
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.encoding import force_bytes, force_str
from django.utils.http import urlsafe_base64_decode, urlsafe_base64_encode

from .auth import login_phone, user_for_phone
from .models import AuditLog, StoreStaff
from .permissions import ROLE_LABELS, ROLE_ORDER
from .tenancy import platform_url

ROLE_HELP = {
    "admin": "Semua menu, termasuk staf, pembayaran, dan langganan.",
    "manager": "Produk, pesanan, promosi, dan tampilan toko.",
    "ops": "Pesanan, pengiriman, dan stok.",
    "warehouse": "Stok, gudang, dan pengemasan.",
    "finance": "Laporan keuangan, pencairan, pajak, dan langganan.",
    "customer_service": "Pesanan dan pelanggan, termasuk membuat pesanan manual.",
    "viewer": "Hanya melihat, tanpa mengubah apa pun.",
    "bookkeeper": "Akuntan: mencatat jurnal, tagihan, biaya, invoice, dan pajak, serta menutup periode. "
        "Tidak menyetujui permintaan bernilai besar dan tidak mengelola langganan.",
    "ar_staff": "Piutang: membuat invoice dan penawaran, menerima pembayaran pelanggan, melihat laporan.",
    "ap_staff": "Utang: pesanan pembelian, penerimaan barang, tagihan supplier dan pembayarannya.",
    "tax_staff": "Pajak: PPN, PPh, SPT, dan profil pajak; melihat pembukuan dan invoice.",
    "cashier": "Kasir: menjual di layar kasir outletnya, membuka dan menutup shift. Tidak membuka menu pembukuan.",
    "accountant": "Auditor eksternal: melihat dan mengunduh semua laporan, buku besar, "
        "pajak, dan paket audit, tanpa bisa mengubah data.",
}


class InviteForm(forms.Form):
    name = forms.CharField(label="Nama", max_length=150)
    contact = forms.CharField(label="Email atau nomor WhatsApp", max_length=254,
        widget=forms.TextInput(attrs={"placeholder": "nama@email.com atau 0812…"}))
    role = forms.ChoiceField(label="Peran", choices=[(code, ROLE_LABELS[code]) for code in ROLE_ORDER])
    password = forms.CharField(label="Kata sandi (opsional)", required=False, strip=False,
        widget=forms.PasswordInput(attrs={"autocomplete": "new-password",
            "placeholder": "Kosongkan untuk kirim link undangan"}),
        help_text="Isi bila Anda ingin membuatkan kata sandinya sendiri, lalu beri tahu orangnya.")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            field.widget.attrs.setdefault("class", "control")

    def clean_contact(self):
        return parse_contact(self.cleaned_data["contact"])


def parse_contact(value):
    """An email (lower case) or an Indonesian WhatsApp number in the login form; ValidationError otherwise."""
    value = (value or "").strip()
    if "@" in value:
        try:
            forms.EmailField().clean(value)
        except forms.ValidationError:
            raise forms.ValidationError("Email tidak valid.") from None
        return value.lower()
    phone = login_phone(value)
    if not phone:
        raise forms.ValidationError("Tulis email atau nomor WhatsApp Indonesia, mis. 081234567890.")
    return phone


def _can_manage(request, store):
    if store.owner_id == request.user.id:
        return True
    from apps.shops import sites, staff_menus
    # An admin limited to some locations or some pages does not manage staff: they could widen their own access.
    return (store.staff_members.filter(user=request.user, role="admin").exists()
        and not sites.limited(request.user, store) and not staff_menus.limited(request.user, store))


class PasswordError(ValueError):
    pass


def may_set_password(store, user):
    """Whether the owner (or a staff admin) of ``store`` may set ``user``'s password: only for an account that is
    staff of this company alone, never a superuser, an owner of any company, or someone working for another
    company (their password is theirs, not this company's)."""
    from .models import Store
    if user.is_superuser or Store.objects.filter(owner=user).exists():
        return False
    return not StoreStaff.objects.filter(user=user).exclude(store=store).exists()


def set_staff_password(store, member, password, *, actor, confirm=None):
    """Set ``member``'s password (Django's validators apply). Signs them out elsewhere (the session hash changes)."""
    from django.contrib.auth.password_validation import validate_password
    from django.core.exceptions import ValidationError
    user = member.user
    if user.id == actor.id:
        raise PasswordError("Ubah kata sandi Anda sendiri di Profil saya.")
    if not may_set_password(store, user):
        raise PasswordError("Akun ini juga dipakai di perusahaan lain, jadi kata sandinya hanya bisa diubah "
            "oleh orangnya sendiri (lewat Lupa kata sandi).")
    if not password:
        raise PasswordError("Isi kata sandi baru.")
    if confirm is not None and password != confirm:
        raise PasswordError("Kedua kata sandi tidak sama.")
    try:
        validate_password(password, user)
    except ValidationError as error:
        raise PasswordError(" ".join(error.messages)) from None
    user.set_password(password)
    user.save(update_fields=["password"])
    AuditLog.objects.create(store=store, actor=actor, action="staff.password_set",
        object_type="User", object_id=str(user.id), details={})


def _find_user(contact):
    User = get_user_model()
    if "@" in contact:
        return (User.objects.filter(username__iexact=contact).first()
            or User.objects.filter(email__iexact=contact).first())
    return user_for_phone(contact)


def sign_in_url(role):
    """Where this person signs in: a cashier at the outlet's own app, everyone else at the back office."""
    from apps.pos.hosts import pos_url
    return pos_url("/kasir/") if role == "cashier" else platform_url("/login/")


def invite_link(user):
    uid = urlsafe_base64_encode(force_bytes(user.pk))
    return platform_url(reverse("staff-invite-accept", args=[uid, default_token_generator.make_token(user)]))


@login_required(login_url="/login/")
def merchant_staff(request):
    from apps.orders.views import _staff_store

    store = _staff_store(request)
    if not _can_manage(request, store):
        raise Http404
    form = InviteForm(request.POST or None)
    invite = None
    if request.method == "POST" and form.is_valid():
        contact, role = form.cleaned_data["contact"], form.cleaned_data["role"]
        name, password = form.cleaned_data["name"], form.cleaned_data.get("password") or ""
        user = _find_user(contact)
        created = user is None
        if user is not None and user.id == store.owner_id:
            messages.info(request, "Itu akun pemilik perusahaan.")
            return redirect("merchant-staff")
        outlet = None
        if role == "cashier":
            from apps.pos import cashiers
            if cashiers.outlets(store):
                try:
                    outlet = cashiers._outlet(store, request.POST.get("outlet"))
                except cashiers.CashierError as error:
                    form.add_error(None, str(error))
                    return render(request, "merchant/staff.html",
                        _staff_context(request, store, form, _staff_rows(store), None))
        if password:
            from django.contrib.auth.password_validation import validate_password
            from django.core.exceptions import ValidationError
            if not created and not may_set_password(store, user):
                form.add_error("password", "Akun ini sudah dipakai di perusahaan lain; ia masuk dengan kata "
                    "sandinya sendiri. Kosongkan kata sandi.")
            else:
                try:
                    validate_password(password, user or get_user_model()(username=contact, first_name=name[:150]))
                except ValidationError as error:
                    form.add_error("password", error)
            if form.errors:
                return render(request, "merchant/staff.html",
                    _staff_context(request, store, form, _staff_rows(store), None))
        from django.db import transaction
        with transaction.atomic():
            if created:
                user = get_user_model()(username=contact, email=contact if "@" in contact else "",
                    first_name=name[:150])
                user.set_unusable_password()
                user.save()
            member, _ = StoreStaff.objects.update_or_create(store=store, user=user,
                defaults={"role": role, "outlet": outlet})
            if password:
                user.set_password(password)
                user.save(update_fields=["password"])
        if request.POST.getlist("sites") and outlet is None:
            from apps.shops import sites
            sites.set_sites(store, member, request.POST.getlist("sites"), actor=request.user)
        AuditLog.objects.create(store=store, actor=request.user, action="staff.invited",
            object_type="User", object_id=str(user.id), details={"role": role, "new": created,
                "password_set": bool(password), **({"outlet": outlet.name} if outlet else {})})
        if password:
            AuditLog.objects.create(store=store, actor=request.user, action="staff.password_set",
                object_type="User", object_id=str(user.id), details={})
            messages.success(request, f"{name} ditambahkan. Ia masuk di "
                f"{sign_in_url(role)} dengan {contact} dan kata sandi yang Anda buat.")
            return redirect("merchant-staff")
        if created or not user.has_usable_password():
            invite = {"name": form.cleaned_data["name"], "link": invite_link(user),
                "contact": contact, "email": "@" in contact, "cashier": role == "cashier",
                "sign_in": sign_in_url(role)}
            if invite["email"]:
                _email_invite(store, user, invite["link"])
            messages.success(request, f"{form.cleaned_data['name']} diundang. Kirim link di bawah "
                "agar ia membuat kata sandi.")
        else:
            messages.success(request, f"{user.get_full_name() or user.username} ditambahkan sebagai "
                f"{dict(InviteForm.base_fields['role'].choices)[role]}. Ia masuk dengan akunnya sendiri.")
        if not invite:
            return redirect("merchant-staff")
        form = InviteForm()
    return render(request, "merchant/staff.html", _staff_context(request, store, form, _staff_rows(store), invite))


def _staff_rows(store):
    from apps.shops import staff_menus
    staff = list(store.staff_members.select_related("user", "outlet").prefetch_related("sites").order_by(
        "user__first_name", "user__username"))
    from .models import TwoFactor
    with_two_step = set(TwoFactor.objects.filter(user__in=[m.user_id for m in staff], confirmed_at__isnull=False)
        .values_list("user_id", flat=True))
    for member in staff:
        member.two_factor = member.user_id in with_two_step
        member.role_label = ROLE_LABELS.get(member.role, member.role)
        member.menu_label = staff_menus.label(store, member)
        member.password_ok = may_set_password(store, member.user)
    return staff


def _staff_context(request, store, form, staff, invite):
    from apps.catalog.models import Warehouse
    from apps.orders.views import _merchant_context
    return _merchant_context(request, store,
        title="Staf", section="staff", form=form, staff=staff, invite=invite,
        locations=list(Warehouse.objects.filter(store=store, is_active=True).order_by("priority", "id")),
        outlets=list(Warehouse.objects.filter(store=store, is_active=True, is_outlet=True).order_by("priority", "id")),
        roles=[(code, ROLE_LABELS[code], ROLE_HELP[code]) for code in ROLE_ORDER])


def _email_invite(store, user, link):
    from django.conf import settings
    try:
        send_mail(f"Undangan staf {store.name} di {settings.PLATFORM_NAME}",
            f"Halo {user.first_name or ''},\n\nAnda diundang mengelola pembukuan {store.name}. Buat kata "
            f"sandi Anda lewat link ini (sekali pakai):\n{link}\n\nSetelah itu masuk di "
            f"{platform_url('/login/')} dengan email ini.\n\n{settings.PLATFORM_NAME}",
            settings.DEFAULT_FROM_EMAIL, [user.email])
    except Exception:  # the invite link is also shown on screen
        import logging
        logging.getLogger(__name__).exception("staff invite email failed")


def _person_page(request, store, member):
    """One person's access on one page: role, which pages, which locations, and how they sign in."""
    from apps.shops import staff_menus
    member = next(m for m in _staff_rows(store) if m.pk == member.pk)
    chosen = set(member.menu)
    groups = [{"label": group["label"], "links": [(key, label, not chosen or bool(chosen & set(key.split())))
        for key, label in group["links"] if key not in staff_menus.MANAGE]}
        for group in staff_menus.choices(store, member.role)]
    context = _staff_context(request, store, None, [], None)
    return render(request, "merchant/staff_person.html", {**context, "member": member, "picked": bool(chosen),
        "page_groups": [group for group in groups if group["links"]],
        "person": member.user.get_full_name() or member.user.username,
        "chosen_sites": {w.pk for w in member.sites.all()}})


@login_required(login_url="/login/")
def merchant_staff_update(request, staff_id):
    """GET: one person's access page. POST: one change to it."""
    from apps.orders.views import _staff_store

    store = _staff_store(request)
    if not _can_manage(request, store):
        raise Http404
    member = get_object_or_404(StoreStaff, id=staff_id, store=store)
    if request.method != "POST":
        return redirect("merchant-profile") if member.user_id == request.user.id else _person_page(request, store, member)
    if member.user_id == request.user.id:
        messages.error(request, "Anda tidak bisa mengubah peran Anda sendiri.")
        return redirect("merchant-staff")
    back = redirect("merchant-staff-update", staff_id=member.pk) if request.POST.get("next") == "person" \
        else redirect("merchant-staff")
    if request.POST.get("action") == "remove":
        member.delete()
        back = redirect("merchant-staff")
        AuditLog.objects.create(store=store, actor=request.user, action="staff.removed",
            object_type="User", object_id=str(member.user_id), details={})
        messages.success(request, "Staf dihapus dari perusahaan ini.")
    elif request.POST.get("action") == "link" and not member.user.has_usable_password():
        messages.success(request, f"Link baru untuk {member.user.get_full_name() or member.user.username}: "
            f"{invite_link(member.user)}")
    elif request.POST.get("action") == "sites":
        from apps.shops import sites
        try:
            chosen = sites.set_sites(store, member, request.POST.getlist("sites"), actor=request.user)
        except sites.SiteError as error:
            messages.error(request, str(error))
        else:
            messages.success(request, "Lokasi " + (member.user.get_full_name() or member.user.username) + ": "
                + (", ".join(w.name for w in chosen) if chosen else "semua lokasi") + ".")
    elif request.POST.get("action") == "password":
        try:
            set_staff_password(store, member, request.POST.get("password", ""), actor=request.user,
                confirm=request.POST.get("password2", ""))
        except PasswordError as error:
            messages.error(request, str(error))
        else:
            messages.success(request, f"Kata sandi {member.user.get_full_name() or member.user.username} disimpan. "
                f"Ia masuk dengan {member.user.username}.")
    elif request.POST.get("action") == "two_factor_reset":
        # A lost phone: the owner (or an every-site admin) clears the second step of an account that is this
        # company's alone; the person sets it up again at the next sign-in when the company requires it.
        if member.user_id == request.user.id or not may_set_password(store, member.user):
            messages.error(request, "Verifikasi dua langkah akun ini hanya bisa diatur oleh orangnya sendiri.")
        else:
            from . import two_factor
            two_factor.turn_off(member.user)
            AuditLog.objects.create(store=store, actor=request.user, action="staff.two_factor_reset",
                object_type="User", object_id=str(member.user_id), details={})
            messages.success(request, f"Verifikasi dua langkah {member.user.get_full_name() or member.user.username} "
                "direset. Ia masuk dengan kata sandi lalu memasang aplikasi lagi.")
    elif request.POST.get("action") == "menu":
        from apps.shops import staff_menus
        keys = [] if request.POST.get("all") else request.POST.getlist("menu")
        name = member.user.get_full_name() or member.user.username
        if not keys and not request.POST.get("all"):
            messages.error(request, "Pilih minimal satu halaman, atau pilih Semua halaman perannya.")
            return back
        try:
            labels = staff_menus.set_menu(store, member, keys, actor=request.user)
        except staff_menus.MenuError as error:
            messages.error(request, str(error))
        else:
            messages.success(request, f"Halaman {name}: " + (", ".join(labels) if labels else "semua halaman perannya") + ".")
    elif request.POST.get("action") == "outlet":
        from apps.pos import cashiers
        try:
            outlet = cashiers.set_outlet(store, member, request.POST.get("outlet"), actor=request.user)
        except cashiers.CashierError as error:
            messages.error(request, str(error))
        else:
            messages.success(request, f"{member.user.get_full_name() or member.user.username} sekarang kasir "
                f"di {outlet.name}.")
    elif request.POST.get("role") in ROLE_HELP:
        member.role = request.POST["role"]
        fields = ["role"]
        note = ""
        if member.role != "cashier" and member.outlet_id:
            member.outlet = None           # only a cashier is pinned to an outlet
            fields.append("outlet")
        elif member.role == "cashier" and not member.outlet_id:
            from apps.pos import cashiers
            choices = cashiers.outlets(store)
            if len(choices) == 1:
                member.outlet = choices[0]
                fields.append("outlet")
                note = f" Ia kasir di {choices[0].name}."
            elif choices:
                note = " Pilih outletnya dengan Atur outlet."
        member.save(update_fields=fields)
        from apps.shops import staff_menus
        if staff_menus.keep_within_role(store, member):
            note += " Pilihan halamannya tidak ada di peran baru, jadi ia sekarang membuka semua halaman peran ini."
        AuditLog.objects.create(store=store, actor=request.user, action="staff.role_changed",
            object_type="User", object_id=str(member.user_id), details={"role": member.role})
        messages.success(request, "Peran diperbarui." + note)
    if request.POST.get("next") == "pos":
        return redirect(reverse("merchant-pos") + "#kasir")
    return back


def staff_invite_accept(request, uidb64, token):
    """The invited person sets their password, then lands in the back office."""
    User = get_user_model()
    try:
        user = User.objects.get(pk=force_str(urlsafe_base64_decode(uidb64)))
    except (User.DoesNotExist, ValueError, TypeError, OverflowError):
        user = None
    valid = user is not None and default_token_generator.check_token(user, token)
    form = SetPasswordForm(user, request.POST or None) if valid else None
    if valid and request.method == "POST" and form.is_valid():
        form.save()
        login(request, user, backend="django.contrib.auth.backends.ModelBackend")
        messages.success(request, "Kata sandi dibuat. Selamat datang!")
        jobs = StoreStaff.objects.filter(user=user)
        if jobs.exists() and not jobs.exclude(role="cashier").exists():
            from apps.pos.hosts import pos_url
            if settings.POS_HOST:          # the cashier app has its own address and sign-in: go there
                logout(request)
                return redirect(pos_url("/kasir/login/"))
            return redirect("pos-app")     # a cashier only: straight to the outlet's app, never the books
        return redirect("merchant-dashboard")
    return render(request, "registration/staff_invite.html", {"form": form, "valid": valid,
        "invited": user if valid else None})


@login_required(login_url="/login/")
def merchant_access(request):
    """Hak akses: who may do what, who holds which role, and the recent changes to roles."""
    from apps.orders.views import _merchant_context, _staff_store

    from . import permissions

    store = _staff_store(request)
    if not _can_manage(request, store):
        raise Http404
    people = [{"name": store.owner.get_full_name() or store.owner.username, "role": "owner",
        "label": "Pemilik", "since": None}]
    for member in store.staff_members.select_related("user").order_by("user__username"):
        people.append({"name": member.user.get_full_name() or member.user.username, "role": member.role,
            "label": permissions.ROLE_LABELS.get(member.role, member.role), "since": None})
    changes = AuditLog.objects.filter(store=store, action__startswith="staff.").select_related("actor").order_by(
        "-created_at")[:20]
    return render(request, "merchant/access.html", _merchant_context(request, store, title="Hak akses",
        section="staff", matrix=permissions.grouped(), role_order=[(r, permissions.ROLE_LABELS[r])
        for r in permissions.ROLE_ORDER], people=people, changes=changes))
