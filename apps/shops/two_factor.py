"""Two-step sign-in (2026-12-18, user: "continue these": security for an accounting system holding company money).

A person may turn on a second step: after the password, the 6-digit code of an authenticator app (TOTP, RFC 6238:
HMAC-SHA1, 30 seconds, one step of clock drift either way), or one of ten one-time recovery codes. Who does not want
an app has the code sent by email instead (2026-12-31, ``TwoFactor.email``; one method at a time, because the weaker
one decides how safe the account is). A company may require it of its owner, admins, managers and finance staff (``Store.require_two_factor``).

How the second step is enforced, for every way of signing in (back office, kasir, partner admin, invite link,
password reset): ``user_logged_in`` marks the session ``tf_pending`` when the account has two-step on, and
``TwoFactorMiddleware`` lets that session open only the code page and sign-out until the code is right. A session
that must still set it up (``tf_setup``) opens only Keamanan akun. Both flags are decided at sign-in and kept in the
session, so no page pays a query for it; a company switching the requirement on reaches people at their next
sign-in. Every sign-in and failed attempt is a ``SignInEvent``."""
import base64
import hashlib
import hmac
import logging
import secrets
import struct
import time
from urllib.parse import quote

from django.conf import settings
from django.contrib.auth.signals import user_logged_in, user_login_failed
from django.core.mail import send_mail
from django.dispatch import receiver
from django.shortcuts import redirect
from django.utils import timezone
from django.utils.crypto import salted_hmac

from apps.integrations.secrets import decrypt, encrypt

from .models import SignInEvent, Store, StoreStaff, TwoFactor

STEP, DIGITS, DRIFT = 30, 6, 1
RECOVERY_COUNT = 10
MAX_TRIES = 5
MAIL_LIFE = 10 * 60                                     # an emailed code: ten minutes, one use
MAIL_WAIT, MAIL_HOUR = 60, 8                            # one a minute, eight an hour for one account
logger = logging.getLogger(__name__)


class TwoFactorError(ValueError):
    pass


# ---------------------------------------------------------------------------
# The code
# ---------------------------------------------------------------------------

def new_secret():
    return base64.b32encode(secrets.token_bytes(20)).decode().rstrip("=")


def code_at(secret, step):
    """The TOTP code of ``secret`` (base32) for 30-second ``step``."""
    key = base64.b32decode(secret + "=" * (-len(secret) % 8), casefold=True)
    digest = hmac.new(key, struct.pack(">Q", step), hashlib.sha1).digest()
    offset = digest[-1] & 15
    number = struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF
    return str(number % 10 ** DIGITS).zfill(DIGITS)


def matching_step(secret, code, *, after=0, now=None):
    """The step whose code is ``code`` (now, or one step either side), never one at or before ``after``."""
    code = "".join(ch for ch in str(code or "") if ch.isdigit())
    if len(code) != DIGITS:
        return None
    current = int((now if now is not None else time.time()) // STEP)
    for step in range(current - DRIFT, current + DRIFT + 1):
        if step > after and hmac.compare_digest(code_at(secret, step), code):
            return step
    return None


def otpauth_uri(secret, account):
    issuer = settings.PLATFORM_NAME
    return (f"otpauth://totp/{quote(issuer)}:{quote(account)}?secret={secret}&issuer={quote(issuer)}"
        f"&digits={DIGITS}&period={STEP}")


def qr_svg(text):
    """Without a fixed size: the viewBox lets the page scale it. With width and height only, the page cut off the
    right and bottom edge and no phone could read it (found 2026-12-31). Four modules of white around it."""
    import segno
    return segno.make(text, error="m").svg_inline(border=4, light="#fff", omitsize=True)


def _hash(code):
    return hashlib.sha256(code.strip().upper().replace("-", "").replace(" ", "").encode()).hexdigest()


def new_recovery_codes():
    """Ten codes like ``7KQ2-M9XD``; only their hashes are kept."""
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    codes = ["".join(secrets.choice(alphabet) for _ in range(8)) for _ in range(RECOVERY_COUNT)]
    return [f"{code[:4]}-{code[4:]}" for code in codes]


# ---------------------------------------------------------------------------
# One person's second step
# ---------------------------------------------------------------------------

def active_for(user):
    return TwoFactor.objects.filter(user=user, confirmed_at__isnull=False).exists()


def start(user):
    """A new key to scan (replaces an unfinished one; an active one stays until the new one is confirmed)."""
    record = TwoFactor.objects.filter(user=user).first()
    secret = new_secret()
    if record and record.active:
        return secret                                   # kept in the session until confirmed
    TwoFactor.objects.update_or_create(user=user, defaults={"secret": encrypt(secret), "confirmed_at": None,
        "last_step": 0, "recovery_codes": [], "email": ""})
    return secret


def confirm(user, secret, code):
    """The first right code turns it on. Returns the recovery codes, shown once."""
    step = matching_step(secret, code)
    if step is None:
        raise TwoFactorError("Kode salah. Ketik 6 angka yang tampil di aplikasi sekarang.")
    codes = new_recovery_codes()
    TwoFactor.objects.update_or_create(user=user, defaults={"secret": encrypt(secret), "confirmed_at": timezone.now(),
        "last_step": step, "recovery_codes": [_hash(code) for code in codes], "email": ""})
    return codes


# ---------------------------------------------------------------------------
# The code by email
# ---------------------------------------------------------------------------

def email_for(user):
    """The address the codes go to, or "" when the account uses an app or no second step."""
    return TwoFactor.objects.filter(user=user, confirmed_at__isnull=False).values_list("email", flat=True).first() or ""


def masked(address):
    name, _, domain = address.partition("@")
    return f"{name[:2]}{'•' * 4}@{domain}"


def _mail_hash(user, address, code):
    return salted_hmac("two-step-email", f"{user.pk}:{address}:{code}", algorithm="sha256").hexdigest()


def mail_waiting(session):
    """Whether this session has an emailed code that can still be typed."""
    sent = session.get("tf_mail")
    return bool(sent) and time.time() < sent["until"] and sent["tries"] < MAX_TRIES


def send_code(user, session, address):
    """Emails a new code to ``address``; an earlier one stops working. The session keeps only its keyed hash."""
    from config.ratelimit import _hit
    sent = session.get("tf_mail")
    if sent and sent["to"] == address and time.time() < sent["at"] + MAIL_WAIT:
        raise TwoFactorError("Kode baru saja dikirim. Tunggu satu menit sebelum meminta lagi.")
    if _hit(f"tf-mail:{user.pk}", 3600)[0] > MAIL_HOUR:
        raise TwoFactorError("Terlalu banyak kode diminta. Coba lagi satu jam lagi, atau pakai kode pemulihan.")
    code = str(secrets.randbelow(10 ** DIGITS)).zfill(DIGITS)
    name = settings.PLATFORM_NAME
    try:
        gone = send_mail(f"Kode masuk {name}", f"Kode verifikasi {name} Anda: {code}\n\n"
            f"Berlaku {MAIL_LIFE // 60} menit dan hanya sekali pakai. Jangan berikan kode ini kepada siapa pun, juga "
            f"kepada orang yang mengaku dari {name}.\n\nTidak sedang masuk? Seseorang mungkin tahu kata sandi Anda. "
            "Segera ganti kata sandi.", settings.DEFAULT_FROM_EMAIL, [address])
    except Exception:                                   # whatever the mail service says, the person needs a way on
        logger.warning("Two-step code could not be emailed to account %s", user.pk, exc_info=True)
        gone = 0
    if not gone:
        raise TwoFactorError("Email tidak bisa dikirim sekarang. Coba lagi nanti.")
    now = time.time()
    session["tf_mail"] = {"to": address, "hash": _mail_hash(user, address, code), "at": now, "until": now + MAIL_LIFE,
        "tries": 0}


def _mail_right(user, session, address, code):
    """Uses the emailed code up when right; five wrong ones make it worthless."""
    if not mail_waiting(session) or session["tf_mail"]["to"] != address:
        return False
    code = "".join(ch for ch in str(code or "") if ch.isdigit())
    if hmac.compare_digest(_mail_hash(user, address, code), session["tf_mail"]["hash"]):
        del session["tf_mail"]
        return True
    session["tf_mail"] = {**session["tf_mail"], "tries": session["tf_mail"]["tries"] + 1}
    return False


def confirm_email(user, session, code):
    """The first right code turns email codes on. Never over an app that is already on: that would make the account
    weaker without asking for the app's code."""
    address = (session.get("tf_mail") or {}).get("to", "")
    if TwoFactor.objects.filter(user=user, confirmed_at__isnull=False, email="").exists():
        raise TwoFactorError("Matikan dulu verifikasi dengan aplikasi.")
    if not address or not _mail_right(user, session, address, code):
        raise TwoFactorError("Kode salah atau sudah lewat 10 menit. Ketik kode dari email terbaru, atau kirim ulang.")
    codes = new_recovery_codes()
    TwoFactor.objects.update_or_create(user=user, defaults={"secret": "", "email": address,
        "confirmed_at": timezone.now(), "last_step": 0, "recovery_codes": [_hash(code) for code in codes]})
    return codes


def check(user, code, *, use=True, session=None):
    """``"code"``, ``"email"`` or ``"recovery"`` when ``code`` is right for ``user``, else None. A code is used once:
    the step, the emailed code or the recovery code can never be used again. An emailed code needs its ``session``."""
    record = TwoFactor.objects.select_for_update().filter(user=user, confirmed_at__isnull=False).first() \
        if use else TwoFactor.objects.filter(user=user, confirmed_at__isnull=False).first()
    if record is None:
        return None
    if record.email and session is not None and _mail_right(user, session, record.email, code):
        return SignInEvent.EMAIL
    step = None if record.email else matching_step(decrypt(record.secret), code, after=record.last_step)
    if step is not None:
        if use:
            record.last_step = step
            record.save(update_fields=["last_step"])
        return SignInEvent.CODE
    hashed = _hash(str(code or ""))
    if len(str(code or "").strip()) >= 8 and hashed in record.recovery_codes:
        if use:
            record.recovery_codes = [value for value in record.recovery_codes if value != hashed]
            record.save(update_fields=["recovery_codes"])
        return SignInEvent.RECOVERY
    return None


def renew_codes(user):
    record = TwoFactor.objects.get(user=user, confirmed_at__isnull=False)
    codes = new_recovery_codes()
    record.recovery_codes = [_hash(code) for code in codes]
    record.save(update_fields=["recovery_codes"])
    return codes


def codes_left(user):
    record = TwoFactor.objects.filter(user=user, confirmed_at__isnull=False).first()
    return len(record.recovery_codes) if record else 0


def remind(request):
    """Whether the bell at the top right asks this person to turn two-step on. Kept in the session, so a page pays no
    query; a session from before the bell looks it up once."""
    user = getattr(request, "user", None)
    if user is None or not user.is_authenticated:
        return False
    if "tf_remind" not in request.session:
        request.session["tf_remind"] = not active_for(user)
    return request.session["tf_remind"]


def turn_off(user):
    TwoFactor.objects.filter(user=user).delete()


def required_for(user):
    """Whether a company this person runs (owner) or helps run (admin, manager, finance) requires two-step.
    A platform admin needs it when PLATFORM_TWO_FACTOR is on; otherwise the bell reminds them, like everyone."""
    if user.is_superuser and settings.PLATFORM_TWO_FACTOR:
        return True
    if Store.objects.filter(owner=user, require_two_factor=True).exists():
        return True
    from .permissions import roles
    return StoreStaff.objects.filter(user=user, role__in=roles("security.two_factor"),
        store__require_two_factor=True).exists()


# ---------------------------------------------------------------------------
# Sign-in
# ---------------------------------------------------------------------------

def _client(request):
    from config.ratelimit import client_ip
    if request is None:
        return "", "", ""
    try:
        host = request.get_host()
    except Exception:  # noqa: BLE001 - a bad Host header must not stop the record
        host = ""
    return client_ip(request)[:64], host[:120], request.META.get("HTTP_USER_AGENT", "")[:300]


def record(request, user, kind, username=""):
    ip, host, agent = _client(request)
    SignInEvent.objects.create(user=user, username=(username or getattr(user, "username", ""))[:150], kind=kind,
        ip=ip, host=host, user_agent=agent)


@receiver(user_logged_in)
def _signed_in(sender, request, user, **kwargs):
    if request is None or not hasattr(request, "session"):
        return
    has = active_for(user)
    request.session["tf_pending"] = has
    request.session["tf_setup"] = (not has) and required_for(user)
    request.session["tf_remind"] = not has
    record(request, user, SignInEvent.PASSWORD)


@receiver(user_login_failed)
def _failed(sender, credentials, request=None, **kwargs):
    from django.contrib.auth import get_user_model
    name = str((credentials or {}).get("username") or "")[:150]
    User = get_user_model()
    user = (User.objects.filter(username__iexact=name).first() or User.objects.filter(email__iexact=name).first()) \
        if name else None
    record(request, user, SignInEvent.FAILED, username=name)


# ---------------------------------------------------------------------------
# Gate
# ---------------------------------------------------------------------------

OPEN_WHILE_PENDING = ("/login/verifikasi/", "/books/logout/", "/kasir/keluar/", "/account/logout/", "/static/",
    "/media/", "/healthz/", "/favicon.ico")
OPEN_WHILE_SETUP = OPEN_WHILE_PENDING + ("/books/akun/keamanan/", "/login/pasang-verifikasi/")


class TwoFactorMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        user = getattr(request, "user", None)
        if user is not None and user.is_authenticated:
            session, path = request.session, request.path
            if session.get("tf_pending") and not path.startswith(OPEN_WHILE_PENDING):
                return redirect(f"/login/verifikasi/?next={quote(request.get_full_path())}")
            if session.get("tf_setup") and user.is_superuser and not path.startswith(OPEN_WHILE_SETUP):
                return redirect("/login/pasang-verifikasi/")            # often in no company: a page of their own
            if session.get("tf_setup") and not session.get("tf_pending") and path.startswith("/books/") \
                    and not path.startswith(OPEN_WHILE_SETUP):
                return redirect("/books/akun/keamanan/?wajib=1")
        return self.get_response(request)
