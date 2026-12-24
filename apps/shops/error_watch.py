"""Galat sistem: server errors and stopped workers, told to the partner (2026-12-19).

Errors are kept by ``config.error_log.ErrorReportHandler``. ``send_alerts`` (worker step ``error_alerts``, every 5
minutes) emails every active superuser the kinds of error seen since their last email, and a background loop
whose heartbeat stopped. Each loop watches the other: the outbox worker checks ``run_books``, and ``run_books``
checks the outbox worker, so one of them can still tell when the other is down."""
from datetime import timedelta

from django.conf import settings
from django.utils import timezone

# How long each loop may be silent before it counts as stopped (run_books runs every 6 hours).
STALE = {"process_outbox": timedelta(minutes=15), "run_books": timedelta(hours=14)}
LOOP_NAMES = {"process_outbox": "Pekerja latar (impor, posting jurnal, email)",
    "run_books": "Pekerja pembukuan harian (run_books)"}
MAX_IN_EMAIL = 20
REFUSED = "error-alerts-refused"


def stopped_loops(now=None, names=None):
    """``[(name, label, last seen or None)]`` for loops whose heartbeat is older than ``STALE``."""
    from apps.integrations.models import WorkerHeartbeat
    now = now or timezone.now()
    seen = dict(WorkerHeartbeat.objects.values_list("name", "last_seen_at"))
    return [(name, LOOP_NAMES[name], seen.get(name)) for name in (names or STALE)
        if seen.get(name) is None or now - seen[name] > STALE[name]]


def loops(now=None):
    """Every loop with its last heartbeat and whether it is stopped, for the Konsol page."""
    from apps.integrations.models import WorkerHeartbeat
    now = now or timezone.now()
    beats = {beat.name: beat for beat in WorkerHeartbeat.objects.all()}
    rows = []
    for name, limit in STALE.items():
        beat = beats.get(name)
        rows.append({"name": name, "label": LOOP_NAMES[name], "last_seen": beat.last_seen_at if beat else None,
            "error": beat.last_error if beat else "", "stopped": beat is None or now - beat.last_seen_at > limit})
    return rows


def _recipients():
    from django.contrib.auth import get_user_model
    return list(get_user_model().objects.filter(is_superuser=True, is_active=True).exclude(email="")
        .values_list("email", flat=True))


def _loop_alert_due(name, now):
    """A stopped loop is emailed once per day, not every 5 minutes."""
    from .models import PlatformLog
    label = f"{name} {timezone.localtime(now).date().isoformat()}"
    return not PlatformLog.objects.filter(action="system.worker_stopped", target_label=label).exists(), label


def send_alerts(now=None, watch=None):
    """Email the partner what went wrong since the last email. ``watch`` names the loops to check (the caller's own
    is left out: it is running). Returns the number of error kinds and loops told."""
    from django.core.cache import cache
    from django.core.mail import send_mail
    from django.urls import reverse

    from . import platform_log
    from .models import ErrorReport
    now = now or timezone.now()
    if cache.get(REFUSED):
        return 0
    recipients = _recipients()
    if not recipients:
        return 0
    from django.db.models import F, Q
    fresh = list(ErrorReport.objects.filter(resolved_at__isnull=True).filter(
        Q(alerted_at__isnull=True) | Q(last_seen__gt=F("alerted_at"))).order_by("-last_seen")[:200])
    down = []
    for name, label, last in stopped_loops(now, watch):
        due, log_label = _loop_alert_due(name, now)
        if due:
            down.append((name, label, last, log_label))
    if not fresh and not down:
        return 0
    name = getattr(settings, "PLATFORM_NAME", "Patuhdata")
    url = settings.PUBLIC_BASE_URL.rstrip("/") + reverse("platform-errors")
    lines = []
    for _key, label, last, _log in down:
        when = timezone.localtime(last).strftime("%d/%m/%Y %H:%M") if last else "belum pernah"
        lines.append(f"- BERHENTI: {label}, terakhir jalan {when}.")
    for report in fresh[:MAX_IN_EMAIL]:
        where = f" di {report.last_method} {report.last_path}" if report.last_path else ""
        lines.append(f"- {report.title} ({report.count}x{where})\n  {report.location}")
    if len(fresh) > MAX_IN_EMAIL:
        lines.append(f"- dan {len(fresh) - MAX_IN_EMAIL} jenis galat lain.")
    subject = (f"{name}: {len(down)} pekerja berhenti" if down and not fresh else
        f"{name}: {len(fresh)} galat sistem" + (f", {len(down)} pekerja berhenti" if down else ""))
    body = ("Yang terjadi di sistem sejak email terakhir:\n\n" + "\n".join(lines)
        + f"\n\nRincian dan jejaknya di Konsol partner › Galat sistem:\n{url}\n\n{name}")
    try:
        send_mail(subject, body, settings.DEFAULT_FROM_EMAIL, recipients)
    except Exception:       # the mail service refuses: try again in an hour, not every 5 minutes
        cache.set(REFUSED, 1, timeout=3600)
        raise
    ErrorReport.objects.filter(pk__in=[report.pk for report in fresh]).update(alerted_at=now)
    for key, label, _last, log_label in down:
        platform_log.log(None, "system.worker_stopped", "Pekerja", log_label, {"pekerja": [None, label]})
    return len(fresh) + len(down)


def open_count(days=7):
    from .models import ErrorReport
    return ErrorReport.objects.filter(resolved_at__isnull=True,
        last_seen__gte=timezone.now() - timedelta(days=days)).count()
