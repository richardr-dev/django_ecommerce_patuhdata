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
# The disc of static/img/brand/icon.svg on a white ring, drawn in the middle of the QR.
LOGO = ('<circle cx="50" cy="50" r="62" fill="#fff"/><circle cx="50" cy="50" r="50" fill="#0b6fb8"/><g fill="none" '
    'stroke="#fff" stroke-width="10"><circle cx="50" cy="50" r="17"/><path d="M33 50V82M67 50V18"/></g>')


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
    """The list in the app shows "Patuhdata: name@company.id". The standard carries no logo: Authy looks one up by the
    issuer name and lets the person change it. Six digits and 30 seconds are what every app assumes, so they are left
    out: a shorter text is a coarser, easier QR."""
    issuer = settings.PLATFORM_NAME
    return (f"otpauth://totp/{quote(issuer)}:{quote(account, safe='@')}?secret={secret}&issuer={quote(issuer)}")


def qr_svg(text):
    """The QR with our disc in the middle. Two things made earlier ones unreadable (found 2026-12-31): a size without
    viewBox, so the page cut it off; and squares of a fraction of a pixel, which leave grey seams. So: a viewBox, a
    width that is a whole number of pixels per square, and sharp edges. Four squares of white around it."""
    import segno
    code = segno.make(text, error="m", micro=False)
    size = code.symbol_size(border=4)[0]
    width = size * max(4, 280 // size)
    disc = size * .17                                        # with its white ring under 3% of the picture
    corner = (size - disc) / 2
    logo = f'<g transform="translate({corner:.2f} {corner:.2f}) scale({disc / 124:.4f}) translate(12 12)">{LOGO}</g></svg>'
    rows = [(x, y) for y, row in enumerate(code.matrix_iter(border=4)) for x, dark in enumerate(row) if dark]
    squares = "".join(f"M{x} {y}h1v1h-1z" for x, y in rows)
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {size} {size}" width="{width}" height="{width}">'
        f'<path fill="#fff" d="M0 0h{size}v{size}h-{size}z"/><path shape-rendering="crispEdges" d="{squares}"/>{logo}')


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


def end_other_sessions(user, session):
    """Signs this account out everywhere but here: a device that signed in before two-step was on was never asked for
    a code. Walks the live sessions, so only behind a button. Returns how many ended."""
    from django.contrib.sessions.models import Session
    mine = [row.pk for row in Session.objects.filter(expire_date__gt=timezone.now()).exclude(
        session_key=session.session_key).iterator() if row.get_decoded().get("_auth_user_id") == str(user.pk)]
    Session.objects.filter(pk__in=mine).delete()
    return len(mine)


def team(store):
    """Who of the owner and staff has two-step on: ``(names on, names not yet)``."""
    people = {store.owner_id: store.owner}
    for member in store.staff_members.filter(user__is_active=True).select_related("user"):
        people[member.user_id] = member.user
    on = set(TwoFactor.objects.filter(user__in=people, confirmed_at__isnull=False).values_list("user_id", flat=True))
    names = sorted((p.get_full_name() or p.username, pk in on) for pk, p in people.items() if p)
    return [name for name, active in names if active], [name for name, active in names if not active]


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
