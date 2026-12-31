"""Keamanan akun (two-step sign-in, recovery codes, sign-in history) and the code page after the password."""
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.shortcuts import redirect, render
from django.utils.http import url_has_allowed_host_and_scheme

from . import two_factor as tf
from .auth import sign_out
from .models import SignInEvent
from .resellers import partner_of


def _safe_next(request, fallback="/books/"):
    target = request.POST.get("next") or request.GET.get("next") or ""
    if target and url_has_allowed_host_and_scheme(target, {request.get_host()}, request.is_secure()) \
            and not target.startswith("/login/verifikasi/"):
        return target
    return fallback


def verify(request):
    """The second step: the code of the authenticator app, or a recovery code. Five wrong codes sign the person out."""
    from apps.pos.hosts import is_pos_host

    if not request.user.is_authenticated:
        return redirect("/login/")
    if not request.session.get("tf_pending"):
        return redirect(_safe_next(request))
    error = ""
    if request.method == "POST":
        with transaction.atomic():
            kind = tf.check(request.user, request.POST.get("code"))
        if kind:
            request.session["tf_pending"] = False
            request.session["tf_tries"] = 0
            tf.record(request, request.user, kind)
            if kind == SignInEvent.RECOVERY:
                left = tf.codes_left(request.user)
                messages.warning(request, f"Kode pemulihan dipakai; sisa {left}. Buat kode baru di Keamanan akun bila "
                    "ponsel Anda hilang.")
            return redirect(_safe_next(request))
        tf.record(request, request.user, SignInEvent.CODE_FAILED)
        tries = request.session.get("tf_tries", 0) + 1
        request.session["tf_tries"] = tries
        if tries >= tf.MAX_TRIES:
            return sign_out(request, "/login/?keluar=1", clear_site_cookies=False)
        error = f"Kode salah. Sisa {tf.MAX_TRIES - tries} kali percobaan."
    return render(request, "registration/two_factor.html", {"error": error, "next": _safe_next(request, ""),
        "logout_url": "/kasir/keluar/" if is_pos_host(request) else "/books/logout/"})


def _confirm(request, secret):
    """The first right code turns two-step on for this session's account. Returns the recovery codes, shown once."""
    codes = tf.confirm(request.user, secret, request.POST.get("code"))
    request.session.pop("tf_new_secret", None)
    request.session["tf_setup"] = request.session["tf_remind"] = False
    tf.record(request, request.user, SignInEvent.CODE)
    return codes


@login_required(login_url="/login/")
def setup(request):
    """The first setup for people of the console (platform admin, reseller), who may belong to no company (Keamanan akun needs one). Only while two-step
    is still off: with it on, a session that knows just the password is held at the code page by the middleware,
    and nobody can put their own phone in the place of the real one here."""
    if not request.user.is_superuser and partner_of(request.user) is None:
        return redirect("merchant-account-security")
    if tf.active_for(request.user):
        request.session["tf_remind"] = False                    # turned on from another device
        return redirect("platform-home")
    secret, codes, error = request.session.get("tf_new_secret"), None, ""
    if request.method == "POST" and secret:
        try:
            codes = _confirm(request, secret)
        except tf.TwoFactorError as problem:
            error = str(problem)
    if not secret:
        secret = request.session["tf_new_secret"] = tf.start(request.user)
    return render(request, "registration/two_factor_setup.html", {"codes": codes, "error": error,
        "must": request.session.get("tf_setup"),
        "qr": tf.qr_svg(tf.otpauth_uri(secret, request.user.email or request.user.username)),
        "key": " ".join(secret[i:i + 4] for i in range(0, len(secret), 4))})


@login_required(login_url="/login/")
def merchant_account_security(request):
    from apps.orders.views import _merchant_context, _staff_store

    from .staff_views import _can_manage

    store = _staff_store(request)
    user = request.user
    action = request.POST.get("action") if request.method == "POST" else ""
    session = request.session
    shown_codes = None
    if action == "start":
        session["tf_new_secret"] = tf.start(user)
        return redirect("merchant-account-security")
    if action == "confirm":
        secret = session.get("tf_new_secret")
        if not secret:
            messages.error(request, "Mulai lagi: tekan Aktifkan verifikasi dua langkah.")
            return redirect("merchant-account-security")
        try:
            shown_codes = _confirm(request, secret)
        except tf.TwoFactorError as error:
            messages.error(request, str(error))
            return redirect("merchant-account-security")
        messages.success(request, "Verifikasi dua langkah aktif. Simpan kode pemulihan di bawah.")
    elif action in ("off", "codes"):
        if not user.check_password(request.POST.get("password") or ""):
            messages.error(request, "Kata sandi salah.")
            return redirect("merchant-account-security")
        with transaction.atomic():
            right = tf.check(user, request.POST.get("code"))
        if not right:
            messages.error(request, "Kode dari aplikasi salah.")
            return redirect("merchant-account-security")
        if action == "off":
            if tf.required_for(user):
                messages.error(request, "Perusahaan Anda mewajibkan verifikasi dua langkah, jadi tidak bisa dimatikan.")
                return redirect("merchant-account-security")
            tf.turn_off(user)
            messages.success(request, "Verifikasi dua langkah dimatikan.")
            return redirect("merchant-account-security")
        shown_codes = tf.renew_codes(user)
        messages.success(request, "Kode pemulihan baru dibuat; kode lama tidak berlaku lagi.")
    elif action == "require" and _can_manage(request, store):
        on = request.POST.get("on") == "1"
        if on and not tf.active_for(user):
            messages.error(request, "Aktifkan verifikasi dua langkah untuk akun Anda sendiri lebih dulu.")
            return redirect("merchant-account-security")
        store.require_two_factor = on
        store.save(update_fields=["require_two_factor"])
        from .audit import log
        log(store, user, "security.two_factor_required" if on else "security.two_factor_optional", store)
        messages.success(request, "Verifikasi dua langkah diwajibkan untuk pemilik, admin, manajer dan keuangan; "
            "berlaku saat mereka masuk berikutnya." if on else "Verifikasi dua langkah tidak lagi diwajibkan.")
        return redirect("merchant-account-security")
    secret = session.get("tf_new_secret")
    account = user.email or user.username
    session["tf_remind"] = not tf.active_for(user)              # also right after it changed on another device
    return render(request, "merchant/account_security.html", _merchant_context(request, store,
        active=tf.active_for(user), secret=secret, qr=tf.qr_svg(tf.otpauth_uri(secret, account)) if secret else "",
        secret_spaced=" ".join(secret[i:i + 4] for i in range(0, len(secret), 4)) if secret else "",
        shown_codes=shown_codes, codes_left=tf.codes_left(user), required=tf.required_for(user),
        must=request.GET.get("wajib") == "1" and session.get("tf_setup"), can_require=_can_manage(request, store),
        events=SignInEvent.objects.filter(user=user).order_by("-at")[:25]))
