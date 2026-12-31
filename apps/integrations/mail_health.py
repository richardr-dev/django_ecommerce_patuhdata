"""Whether email still goes out (2027 readiness, 2026-12-31).

The mail service refused every email for ten days and nobody knew: the alert about it is itself an email. Every
backend in ``apps.integrations.email`` now reports here, and the partner console, the forgotten-password page and
the 5-minute worker read it. Two rows of ``WorkerHeartbeat`` are enough: ``email_ok`` (the last one that went out)
and ``email_failed`` (since when none did, with the reason), which the next email that goes out removes."""
import logging
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone

OK, FAILED = "email_ok", "email_failed"
QUIET = timedelta(minutes=10)               # a working service writes at most this often
logger = logging.getLogger(__name__)


def _rows():
    from .models import WorkerHeartbeat
    return {row.name: row for row in WorkerHeartbeat.objects.filter(name__in=(OK, FAILED))}


def sent():
    from .models import WorkerHeartbeat
    try:
        with transaction.atomic():
            rows = _rows()
            if FAILED in rows:
                rows[FAILED].delete()
            if OK not in rows or FAILED in rows or timezone.now() - rows[OK].last_seen_at > QUIET:
                WorkerHeartbeat.beat(OK)
    except Exception:               # keeping score must never stop an email
        logger.warning("Email health not kept", exc_info=True)


def failed(error):
    from .models import WorkerHeartbeat
    try:
        with transaction.atomic():
            row, new = WorkerHeartbeat.objects.get_or_create(name=FAILED,
                defaults={"last_seen_at": timezone.now(), "last_error": str(error)[:500]})
            if not new and row.last_error != str(error)[:500]:
                row.last_error = str(error)[:500]
                row.save(update_fields=["last_error"])
    except Exception:
        logger.warning("Email health not kept", exc_info=True)


def is_down():
    """Whether the newest email was refused by the service."""
    return FAILED in _rows()


def service():
    if settings.EMAIL_BACKEND.endswith("Smtp2goBackend"):
        return "SMTP2GO"
    return settings.EMAIL_HOST if "smtp" in settings.EMAIL_BACKEND.lower() else "mode uji (tidak dikirim)"


def state():
    """For the console: service, sender, last success, and since when and why it fails."""
    rows = _rows()
    bad = rows.get(FAILED)
    return {"service": service(), "sender": settings.DEFAULT_FROM_EMAIL, "down": bad is not None,
        "last_ok": rows[OK].last_seen_at if OK in rows else None, "since": bad.last_seen_at if bad else None,
        "reason": bad.last_error if bad else ""}
