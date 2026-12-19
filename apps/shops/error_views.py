"""Konsol partner › Galat sistem: server errors grouped by kind, and whether the background loops run."""
from django.contrib import messages
from django.shortcuts import redirect, render
from django.utils import timezone

from . import error_watch, platform_log
from .models import ErrorReport

STATES = [("open", "Belum selesai"), ("done", "Selesai"), ("all", "Semua")]


def platform_errors(request):
    if not request.user.is_superuser:
        messages.error(request, "Halaman galat sistem hanya untuk akun partner platform.")
        return redirect("merchant-dashboard")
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
        "counts": counts, "loops": error_watch.loops(), "recipients": error_watch._recipients()})
