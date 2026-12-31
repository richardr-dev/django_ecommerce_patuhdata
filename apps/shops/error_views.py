"""Konsol partner › Galat sistem: server errors grouped by kind, and whether the background loops run."""
from django.conf import settings
from django.contrib import messages
from django.core.mail import send_mail
from django.shortcuts import redirect, render
from django.utils import timezone

from apps.integrations import mail_health

from . import error_watch, platform_log
from .models import ErrorReport

STATES = [("open", "Belum selesai"), ("done", "Selesai"), ("all", "Semua")]


def _test_email(request):
    """One real email to the partner's own address, with the answer of the mail service on screen."""
    address = request.user.email
    if not address:
        messages.error(request, "Isi email akun Anda di Profil saya, supaya ada alamat untuk email uji.")
        return
    name = settings.PLATFORM_NAME
    try:
        count = send_mail(f"Email uji {name}", f"Email dari {name} terkirim. Tidak perlu dibalas.",
            settings.DEFAULT_FROM_EMAIL, [address])
    except Exception as error:  # noqa: BLE001 - the answer is what this is for
        messages.error(request, f"Email uji ditolak: {str(error)[:300]}")
        return
    if count:
        messages.success(request, f"Email uji diterima layanan email untuk {address}. Periksa kotak masuk dan spam.")
    else:
        messages.error(request, f"Email uji tidak dikirim: {address} bukan alamat yang bisa menerima email.")


def platform_errors(request):
    if not request.user.is_superuser:
        messages.error(request, "Halaman galat sistem hanya untuk akun partner platform.")
        return redirect("merchant-dashboard")
    if request.method == "POST" and request.POST.get("action") == "test_email":
        _test_email(request)
        return redirect("platform-errors")
    if request.method == "POST":
        found = ErrorReport.objects.filter(resolved_at__isnull=True)
        if request.POST.get("action") != "resolve_all":
            found = found.filter(pk=request.POST.get("id") if str(request.POST.get("id", "")).isdigit() else 0)
        titles = list(found.values_list("title", flat=True)[:5])
        done = found.update(resolved_at=timezone.now())
        if done:
            platform_log.log(request.user, "system.errors_resolved", "Galat sistem", f"{done} jenis galat",
                {"galat": [None, ", ".join(titles)[:500]]})
            messages.success(request, f"{done} jenis galat ditandai selesai. Bila muncul lagi, galat itu terbuka "
                "lagi dan dikirim ke email Anda.")
        return redirect(request.get_full_path())
    state = request.GET.get("status", "open")
    state = state if state in dict(STATES) else "open"
    reports = ErrorReport.objects.all()
    counts = {"open": reports.filter(resolved_at__isnull=True).count(),
        "done": reports.filter(resolved_at__isnull=False).count(), "all": reports.count()}
    if state == "open":
        reports = reports.filter(resolved_at__isnull=True)
    elif state == "done":
        reports = reports.filter(resolved_at__isnull=False)
    return render(request, "platform/errors.html", {"reports": reports[:200], "state": state, "states": STATES,
        "counts": counts, "loops": error_watch.loops(), "recipients": error_watch._recipients(),
        "mail": mail_health.state()})
