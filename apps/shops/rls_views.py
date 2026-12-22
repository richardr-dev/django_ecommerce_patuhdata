"""Konsol partner › Keamanan data: is one company's data kept from another by the database (``rls``)?"""
from django.contrib import messages
from django.shortcuts import redirect, render

from . import platform_log, rls
from .models import PlatformLog

TESTED = "system.rls_tested"


def platform_data_security(request):
    """Status only: there is no switch here, so a stolen password cannot take the protection off."""
    if not request.user.is_superuser:
        messages.error(request, "Halaman keamanan data hanya untuk akun partner platform.")
        return redirect("merchant-dashboard")
    if request.method == "POST":
        try:
            results = rls.self_test()
        except rls.RowSecurityError as error:
            messages.error(request, str(error))
            return redirect("platform-data-security")
        failed = [f"{row['table']}: {row['problem']}" for row in results if not row["ok"]]
        empty = sum(not row["tried"] for row in results)
        result = "; ".join(failed) or "Lulus" + (f" ({empty} tabel masih kosong)" if empty else "")
        platform_log.log(request.user, TESTED, "Keamanan data", "Uji pemisahan perusahaan",
            {"lulus": [None, not failed], "hasil": [None, result[:500]]})
        if failed:
            messages.error(request, "Uji pemisahan GAGAL: " + result)
        else:
            messages.success(request, "Uji pemisahan lulus: satu perusahaan tidak bisa membaca atau mengubah data "
                "perusahaan lain di tabel yang dilindungi.")
        return redirect("platform-data-security")
    last = PlatformLog.objects.filter(action=TESTED).order_by("-created_at").first()
    return render(request, "platform/data_security.html", {"s": rls.status(), "last": last,
        "last_ok": bool(last and (last.changes.get("lulus") or [None, False])[1]),
        "last_result": last and (last.changes.get("hasil") or [None, ""])[1]})
