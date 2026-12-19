"""Keeps every ERROR log as an ``ErrorReport`` (Konsol partner › Galat sistem), grouped by kind of error.

Loaded by ``LOGGING`` before the apps, so models are imported only when a record arrives. Never raises: a failing
write (the database is down, or the error happened inside a transaction that is broken) is dropped, and the
console handler still has the record."""
import hashlib
import logging
import os
import threading
import traceback

_busy = threading.local()
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUR_CODE = (os.path.join(ROOT, "apps") + os.sep, os.path.join(ROOT, "config") + os.sep)


def _ours(path):
    return path.startswith(OUR_CODE) and os.sep + "migrations" + os.sep not in path


def describe(record):
    """``(fingerprint, title, location, traceback text, kind)`` for one log record."""
    location, text = "", ""
    if record.exc_info and record.exc_info[1] is not None:
        kind_name = type(record.exc_info[1]).__name__
        message = str(record.exc_info[1]).strip().splitlines()[0] if str(record.exc_info[1]).strip() else ""
        title = f"{kind_name}: {message}" if message else kind_name
        frames = traceback.extract_tb(record.exc_info[2])
        ours = [frame for frame in frames if _ours(frame.filename)]
        frame = (ours or frames or [None])[-1]
        if frame is not None:
            location = f"{os.path.relpath(frame.filename, ROOT)}:{frame.lineno} ({frame.name})"
        text = "".join(traceback.format_exception(*record.exc_info))
        key = f"{record.name}|{kind_name}|{location}"
    else:
        title = record.getMessage().strip().splitlines()[0] if record.getMessage().strip() else record.name
        location = f"{os.path.relpath(record.pathname, ROOT)}:{record.lineno}" if record.pathname else ""
        key = f"{record.name}|{record.msg}|{location}"   # the unformatted message: ids do not split a group
    if record.name == "django.request":
        kind = "request"
    elif record.name.startswith("niagakit.worker") or "management" in (record.pathname or ""):
        kind = "worker"
    else:
        kind = "log"
    return hashlib.sha1(key.encode()).hexdigest(), title[:300], location[:300], text[-20000:], kind


class ErrorReportHandler(logging.Handler):
    def __init__(self, level=logging.ERROR):
        super().__init__(level)

    def emit(self, record):
        if getattr(_busy, "on", False):
            return
        _busy.on = True
        try:
            from django.conf import settings
            if not getattr(settings, "ERROR_REPORTS", True):
                return
            save(record)
        except Exception:  # noqa: BLE001, S110 - a log handler must never break the code that logged
            pass
        finally:
            _busy.on = False


def _host(request):
    try:
        return request.get_host() if request is not None else ""
    except Exception:  # noqa: BLE001 - DisallowedHost is itself a reason to log
        return (request.META.get("HTTP_HOST", "") if request is not None else "")


def save(record):
    from django.db import transaction
    from django.db.models import F
    from django.utils import timezone

    from apps.shops.models import ErrorReport

    fingerprint, title, location, text, kind = describe(record)
    request = getattr(record, "request", None)
    user = getattr(request, "user", None)
    seen = {"last_seen": timezone.now(), "title": title, "location": location, "traceback": text,
        "last_path": (getattr(request, "path", "") or "")[:300], "last_method": (getattr(request, "method", "")
        or "")[:10], "last_user_id": user.pk if getattr(user, "is_authenticated", False) else None,
        "last_host": _host(request)[:120],
        "request_id": str(getattr(record, "request_id", "") or getattr(request, "request_id", "") or "")[:64]}
    with transaction.atomic():
        updated = ErrorReport.objects.filter(fingerprint=fingerprint).update(count=F("count") + 1,
            resolved_at=None, **seen)
        if not updated:
            ErrorReport.objects.create(fingerprint=fingerprint, kind=kind, logger=record.name[:120],
                first_seen=seen["last_seen"], **seen)
