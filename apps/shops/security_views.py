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
    """The second step: the code of the authenticator app or from the email, or a recovery code. Five wrong codes sign
    the person out."""
    from apps.pos.hosts import is_pos_host

    if not request.user.is_authenticated:
        return redirect("/login/")
    if not request.session.get("tf_pending"):
        return redirect(_safe_next(request))
    error, address = "", tf.email_for(request.user)
    resend = request.POST.get("action") == "resend"
    if address and (resend or request.method == "GET" and not tf.mail_waiting(request.session)):
        try:
            tf.send_code(request.user, request.session, address)
        except tf.TwoFactorError as problem:
            error = str(problem)
    if request.method == "POST" and not resend:
        with transaction.atomic():
            kind = tf.check(request.user, request.POST.get("code"), session=request.session)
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
    return render(request, "registration/two_factor.html", {"error": error,
        "email": tf.masked(address) if address else "", "sent": tf.mail_waiting(request.session), "next": _safe_next(request, ""),
        "logout_url": "/kasir/keluar/" if is_pos_host(request) else "/books/logout/"})


def _confirm(request, secret, *, by_email=False):
    """The first right code turns two-step on for this session's account. Returns the recovery codes, shown once."""
    code = request.POST.get("code")
    if tf.active_for(request.user) and not request.session.get("tf_may_move"):
        raise tf.TwoFactorError("Verifikasi dua langkah sudah aktif. Untuk pindah, isi dulu kode yang sekarang.")
    codes = tf.confirm_email(request.user, request.session, code) if by_email else tf.confirm(request.user, secret, code)
    for key in ("tf_new_secret", "tf_may_move"):
        request.session.pop(key, None)
    request.session["tf_setup"] = request.session["tf_remind"] = False
    tf.record(request, request.user, SignInEvent.EMAIL if by_email else SignInEvent.CODE)
    return codes


class SignedOut(Exception):
    """Five wrong codes on a page that is already open: whoever sits there must sign in again."""


def _need_code(request):
    """The present code (app, email or recovery) before the second step itself is changed."""
    with transaction.atomic():
        right = tf.check(request.user, request.POST.get("code"), session=request.session)
    if right:
        request.session["tf_tries"] = 0
        return
    tf.record(request, request.user, SignInEvent.CODE_FAILED)
    request.session["tf_tries"] = request.session.get("tf_tries", 0) + 1
    if request.session["tf_tries"] >= tf.MAX_TRIES:
        raise SignedOut
    raise tf.TwoFactorError("Kode salah.")


def _change(request, action):
    """What a person may do with their second step, the same for a company and the console. Returns new recovery codes
    to show once, or None. Raises TwoFactorError with the words for the screen."""
    user, session = request.user, request.session
    if action == "start":
        if tf.active_for(user):                         # an unattended screen must not be enough to take it over
            _need_code(request)
            session["tf_may_move"] = True
        session["tf_new_secret"] = tf.start(user)
    elif action == "cancel":
        for key in ("tf_new_secret", "tf_may_move"):
            session.pop(key, None)
    elif action == "mail":
        _send_first(request)
        messages.success(request, "Kode dikirim ke email Anda. Periksa juga folder spam.")
    elif action == "mail_code" and tf.email_for(user):  # for the forms that ask for the present code
        tf.send_code(user, session, tf.email_for(user))
        messages.success(request, "Kode dikirim ke email Anda. Periksa juga folder spam.")
    elif action in ("confirm", "mail_confirm"):
        secret = session.get("tf_new_secret")
        if not secret and action == "confirm":
            raise tf.TwoFactorError("Mulai lagi: tekan Aktifkan verifikasi dua langkah.")
        codes = _confirm(request, secret, by_email=action == "mail_confirm")
        messages.success(request, "Verifikasi dua langkah aktif. Simpan kode pemulihan di bawah.")
        return codes
    elif action in ("off", "codes") and tf.active_for(user):
        if not user.check_password(request.POST.get("password") or ""):
            raise tf.TwoFactorError("Kata sandi salah.")
        if action == "off" and tf.required_for(user):
            raise tf.TwoFactorError("Akun Anda wajib memakai verifikasi dua langkah, jadi tidak bisa dimatikan.")
        _need_code(request)
        if action == "codes":
            messages.success(request, "Kode pemulihan baru dibuat; kode lama tidak berlaku lagi.")
            return tf.renew_codes(user)
        tf.turn_off(user)
        messages.success(request, "Verifikasi dua langkah dimatikan.")
    elif action == "others":
        ended = tf.end_other_sessions(user, session)
        messages.success(request, f"{ended} perangkat lain dikeluarkan." if ended else
            "Tidak ada perangkat lain yang sedang masuk.")
    return None


def _new_mail(request):
    """The address of an emailed code that is waiting to turn two-step on, or ""."""
    return request.session["tf_mail"]["to"] if tf.mail_waiting(request.session) else ""


def _send_first(request):
    """Emails the code that turns email codes on, to the contact address of the account."""
    if not request.user.email:
        raise tf.TwoFactorError("Isi dulu email Anda di Profil saya.")
    if tf.active_for(request.user):
        raise tf.TwoFactorError("Verifikasi dua langkah sudah aktif.")
    tf.send_code(request.user, request.session, request.user.email)
    request.session.pop("tf_new_secret", None)


@login_required(login_url="/login/")
def setup(request):
    """The second step for people of the console (platform admin, reseller), who may belong to no company (Keamanan akun
    needs one): the first setup, and afterwards recovery codes, another phone and turning it off. With two-step on, a
    session that knows just the password is held at the code page by the middleware and never reaches this."""
    if not request.user.is_superuser and partner_of(request.user) is None:
        return redirect("merchant-account-security")
    session, user = request.session, request.user
    action, codes, error = request.POST.get("action") or "confirm", None, ""
    if request.method == "POST":
        try:
            codes = _change(request, action)
        except SignedOut:
            return sign_out(request, "/login/?keluar=1", clear_site_cookies=False)
        except tf.TwoFactorError as problem:
            error = str(problem)
        if codes is None and not error and action not in ("mail", "start"):
            return redirect("two-factor-setup")
    active = tf.active_for(user)
    session["tf_remind"] = not active
    secret = session.get("tf_new_secret")
    if not secret and not active:
        secret = session["tf_new_secret"] = tf.start(user)
    context = {"codes": codes, "error": error, "active": active, "must": session.get("tf_setup"),
        "own_email": user.email, "logout_url": "/books/logout/"}
    if active and not secret:
        address = tf.email_for(user)
        return render(request, "registration/two_factor_manage.html", {**context, "left": tf.codes_left(user),
            "email_method": tf.masked(address) if address else "", "required": tf.required_for(user)})
    return render(request, "registration/two_factor_setup.html", {**context,
        "mail": action in ("mail", "mail_confirm") and _new_mail(request),
        "qr": tf.qr_svg(tf.otpauth_uri(secret, user.email or user.username)) if secret else "",
        "key": " ".join(secret[i:i + 4] for i in range(0, len(secret), 4)) if secret else ""})


@login_required(login_url="/login/")
def merchant_account_security(request):
    from apps.orders.views import _merchant_context, _staff_store

    from .staff_views import _can_manage

    store = _staff_store(request)
    user = request.user
    action = request.POST.get("action") if request.method == "POST" else ""
    session = request.session
    shown_codes = None
    if action in ("start", "cancel", "mail", "mail_code", "confirm", "mail_confirm", "off", "codes", "others"):
        try:
            shown_codes = _change(request, action)
        except SignedOut:
            return sign_out(request, "/login/?keluar=1", clear_site_cookies=False)
        except tf.TwoFactorError as error:
            messages.error(request, str(error))
        if shown_codes is None:
            return redirect("merchant-account-security")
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
        email_method=tf.masked(tf.email_for(user)) if tf.email_for(user) else "", new_mail="" if tf.active_for(user)
            else _new_mail(request), shown_codes=shown_codes, codes_left=tf.codes_left(user), required=tf.required_for(user),
        must=request.GET.get("wajib") == "1" and session.get("tf_setup"), can_require=_can_manage(request, store),
        team=tf.team(store) if _can_manage(request, store) else None,
        events=SignInEvent.objects.filter(user=user).order_by("-at")[:25]))
